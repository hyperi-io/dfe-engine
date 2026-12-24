#  Project:      dfe-engine
#  File:         tests/integration/test_schema/test_ddl_text_ch.py
#  Purpose:      Accepted column text makes the table it says on real ClickHouse, refused text none
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The column text the engine splices into DDL, applied through ``execute`` as a deploy does."""

import pytest

from dfe_engine.schema.applier import plan_source_table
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


def test_an_enum_whose_default_lists_its_values_makes_its_column(
    manager_client, clickhouse_test_database
):
    db = clickhouse_test_database
    generator = DDLGenerator(TypeRegistry.default())
    config = DDLConfig(db=db)
    status = SchemaColumn.model_validate(
        {"name": "status", "type": "enum", "attribute": ["not_null"], "default": "'a' = 1, 'b' = 2"}
    )

    manager_client.execute(generator.generate_create_table("made", [KEY, status], config))
    manager_client.execute(generator.generate_create_table("grown", [KEY], config))
    manager_client.execute(generator.generate_alter_add_column("grown", status, config))

    for table in ("made", "grown"):
        manager_client.execute(f"INSERT INTO {db}.{table} (id) VALUES (1)")
        assert manager_client.query(f"SELECT status FROM {db}.{table}").result_rows == [("a",)]


def test_brackets_move_nothing_on_a_table_made_without_them(
    manager_client, clickhouse_test_database
):
    db = clickhouse_test_database
    generator = DDLGenerator(TypeRegistry.default())
    config = DDLConfig(db=db)
    expressions = {"DEFAULT": "id + 1", "MATERIALIZED": "id * 2", "ALIAS": "id - 3"}
    columns = [KEY]
    for kind, expression in expressions.items():
        attribute = ["not_null"] if kind == "DEFAULT" else ["not_null", kind.lower()]
        # The override leaves the codec out, which ClickHouse refuses on an ALIAS.
        column = {"name": kind.lower(), "ch_override": "Int64", "attribute": attribute}
        columns.append(
            SchemaColumn.model_validate(
                {**column, "type": "integer", "default": expression, "comment": "kept"}
            )
        )
    with_brackets = generator.generate_create_table("t", columns, config)
    without = with_brackets
    for kind, expression in expressions.items():
        assert f"{kind} ({expression})" in with_brackets
        without = without.replace(f"{kind} ({expression})", f"{kind} {expression}")

    def plan(create: str) -> tuple[str, ...]:
        planned = plan_source_table(manager_client, create, database=db, table="t", ttl_days=None)
        assert planned.exists
        return planned.statements

    manager_client.execute(without)
    assert plan(with_brackets) == ()
    manager_client.execute(f"DROP TABLE {db}.t SYNC")
    manager_client.execute(with_brackets)
    assert plan(with_brackets) == plan(without) == ()
    manager_client.execute(f"INSERT INTO {db}.t (id) VALUES (5)")
    row = manager_client.query(f"SELECT default, materialized, alias FROM {db}.t").result_rows
    assert row == [(6, 10, 2)]
