#  Project:      dfe-engine
#  File:         tests/integration/test_schema/test_source_views_ch.py
#  Purpose:      Naming-standard views built, rebuilt and read on a real ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Deploy a source's sigma, ECS and CIM views against a live server, from the shipped maps.

ClickHouse refuses a whole view (code 47) when any one of its columns is missing,
and the default maps name far more columns than any one table holds. These run
the build and deploy functions the source deploy endpoint runs, with the maps the
installed dfe-schemas seeds, and then ask the server what it created.
"""

import json
from pathlib import Path

import dfe_schemas
import pytest
from dfe_schemas.clickhouse import PlatformProbe

from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.fieldmap.remap_view import (
    RemapColumn,
    RemapViewDefinition,
    build_remap_view_ddl,
)
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
from dfe_engine.schema.schema_loader import resolve_registry_path
from dfe_engine.settings import (
    ClickHouseSettings,
    DFESettings,
    FieldMapSettings,
    SchemasSettings,
    SourceSettings,
)
from dfe_engine.source.deployment import (
    SchemaDeployResult,
    SourceDeploymentStore,
    execute_ddl,
    plan_deploy_statements,
    run_source_build,
)
from dfe_engine.source.models import Source
from dfe_engine.source.view_converge import converge_source_views
from dfe_engine.yaml_utils import yaml_dump, yaml_load

pytestmark = pytest.mark.integration

SHIPPED_SCHEMAS = Path(dfe_schemas.__file__).parent / "data"

# Some targets of the shipped sigma, ECS and CIM maps, and none of the others.
CARRIED = [
    "event_code",
    "event_action",
    "process_executable",
    "process_command_line",
    "process_name",
    "file_path",
    "host_name",
    "user_name",
    "source_ip",
]


@pytest.fixture
def source_database(clickhouse_test_database):
    """A throwaway Replicated database for one deploy, dropped afterwards."""
    return clickhouse_test_database


@pytest.fixture
def seeded_maps(tmp_path):
    """A field-map registry over the maps the installed dfe-schemas ships."""
    registry = FieldMapRegistry(tmp_path / "field-maps", writable=True, refresh_interval=0)
    try:
        yield registry
    finally:
        registry.close()


def _shipped_map(standard: str) -> dict[str, str]:
    return yaml_load(resolve_registry_path("field-maps") / standard / "_default.yaml")["mappings"]


def _deploy(
    manager_client, db: str, source: Source, schemas_dir: Path, maps, settings=None
) -> dict[str, str]:
    """Build and apply *source* the way the deploy endpoint does. Return the view DDLs."""
    platform = PlatformProbe(manager_client).platform
    result = run_source_build(
        source,
        version_id=source.runtime_version_id(),
        schemas_base_dir=schemas_dir,
        platform=platform,
        settings=settings or DFESettings(env="dev"),
        field_map_registry=maps,
    )
    assert not result.validation_errors, result.validation_errors
    # The builder here only renders ALTERs for an existing table. The views come from result.
    statements, _ = plan_deploy_statements(
        SchemaBuilderV2(platform=platform),
        source,
        source.runtime_version_id(),
        result,
        db=db,
        ch_client=manager_client,
    )[:2]
    for statement in statements:
        execute_ddl(manager_client, statement)
    return result.view_ddls


def _tables(ch_client, db: str) -> dict[str, str]:
    rows = ch_client.query(
        "SELECT name, engine FROM system.tables WHERE database = {db:String}",
        parameters={"db": db},
    ).result_rows
    return {str(name): str(engine) for name, engine in rows}


def _columns(ch_client, db: str, table: str) -> set[str]:
    rows = ch_client.query(
        "SELECT name FROM system.columns WHERE database = {db:String} AND table = {tbl:String}",
        parameters={"db": db, "tbl": table},
    ).result_rows
    return {str(row[0]) for row in rows}


def test_shipped_maps_deploy_views_over_only_the_columns_a_table_carries(
    tmp_path, ch_client, manager_client, source_database, seeded_maps
):
    """Each view is created, carries every usable alias and none of the dropped ones."""
    yaml_dump(
        {"columns": [{"name": name, "type": "string"} for name in CARRIED]},
        tmp_path / "carried.yaml",
    )
    source = Source.model_validate(
        {
            "source": "winlike",
            "match": {"field": "tags.collector.type", "value": "winlike"},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "schema": {"ttl_days": 30, "engine": "", "meta_schema": "carried.yaml"},
            "views": [
                {"standard": "sigma"},
                {"standard": "ecs"},
                # An operator's inline mapping to a column the table lacks.
                {"standard": "cim", "custom_mappings": {"vendor_product": "no_such_column"}},
            ],
        }
    )

    view_ddls = _deploy(manager_client, source_database, source, tmp_path, seeded_maps)

    assert set(view_ddls) == {"sigma", "ecs", "cim"}
    tables = _tables(ch_client, source_database)
    table_columns = _columns(ch_client, source_database, "winlike")
    for standard in ("sigma", "ecs", "cim"):
        view = f"winlike_{standard}"
        assert tables.get(view) == "View", f"{view} was not created: {tables}"
        shipped = _shipped_map(standard)
        if standard == "cim":
            shipped = {**shipped, "vendor_product": "no_such_column"}
        usable = {f for f, col in shipped.items() if col in table_columns}
        dropped = {f for f, col in shipped.items() if col not in table_columns}
        assert usable, f"no shipped {standard} target is in {sorted(table_columns)}"
        assert dropped, f"every shipped {standard} target is carried, so nothing was proved"
        view_columns = _columns(ch_client, source_database, view)
        assert usable <= view_columns, sorted(usable - view_columns)
        # A dropped alias that is also a physical column comes through SELECT *.
        assert not (dropped - table_columns) & view_columns

    # The views answer with the row's values under the standard's names.
    ch_client.command(
        f"INSERT INTO `{source_database}`.`winlike` (event_code, process_executable, file_path, "
        "host_name, process_name) VALUES ('4688', 'C:\\\\cmd.exe', 'C:\\\\a.txt', 'ws01', 'cmd.exe')"
    )
    sigma = ch_client.query(
        f"SELECT EventID, Image, TargetFilename FROM `{source_database}`.`winlike_sigma`"
    ).result_rows
    ecs = ch_client.query(f"SELECT `host.name` FROM `{source_database}`.`winlike_ecs`").result_rows
    cim = ch_client.query(
        f"SELECT process_name, file_path FROM `{source_database}`.`winlike_cim`"
    ).result_rows
    assert sigma == [("4688", "C:\\cmd.exe", "C:\\a.txt")]
    assert ecs == [("ws01",)]
    assert cim == [("cmd.exe", "C:\\a.txt")]


def test_dfe_alerts_sigma_view_is_skipped_and_its_deploy_applies(
    ch_client, manager_client, source_database, seeded_maps
):
    """The shipped dfe-alerts source declares a sigma view over a table holding no target."""
    definition = yaml_load(SHIPPED_SCHEMAS / "sources" / "dfe-alerts.yaml")
    source = Source.model_validate({**definition, "source": "dfe-alerts"})
    assert source.view_for("sigma") is not None, "dfe-alerts no longer declares a sigma view"

    view_ddls = _deploy(manager_client, source_database, source, SHIPPED_SCHEMAS, seeded_maps)

    assert "sigma" not in view_ddls
    tables = _tables(ch_client, source_database)
    assert "dfe-alerts" in tables
    assert "dfe-alerts_sigma" not in tables

    # Without the filter the same deploy carries the whole default map, which the
    # server refuses: this is the statement the filter keeps out.
    every_field = [
        RemapColumn(field=name, source_column=column)
        for name, column in _shipped_map("sigma").items()
    ]
    unfiltered = build_remap_view_ddl(
        RemapViewDefinition(standard="sigma", source_name="dfe-alerts", columns=every_field),
        db=source_database,
    )
    with pytest.raises(Exception, match=r"(?s)UNKNOWN_IDENTIFIER|Code: 47"):
        ch_client.command(unfiltered)


# -- Views follow the field maps and the default standard without a deploy ----


def _settings(tmp_path: Path, db: str, default_standard: str) -> DFESettings:
    return DFESettings(
        env="dev",
        clickhouse=ClickHouseSettings(data_database=db),
        schemas=SchemasSettings(schemas_dir=str(tmp_path)),
        fieldmap=FieldMapSettings(default_standard=default_standard),
        source=SourceSettings(
            builds_dir=str(tmp_path / "source-builds"),
            plans_dir=str(tmp_path / "source-plans"),
            deploys_dir=str(tmp_path / "source-deploys"),
        ),
    )


def _deployed_source(
    manager_client, db: str, tmp_path: Path, maps, name: str, views: list[dict]
) -> Source:
    """A source whose table and views are applied and recorded, as a deploy leaves them."""
    yaml_dump(
        {"columns": [{"name": "user_name", "type": "string"}]},
        tmp_path / "people.yaml",
    )
    source = Source.model_validate(
        {
            "source": name,
            "match": {"field": "tags.collector.type", "value": name},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "schema": {"ttl_days": 30, "meta_schema": "people.yaml"},
            "views": views,
        }
    )
    settings = _settings(tmp_path, db, "ecs")
    view_ddls = _deploy(manager_client, db, source, tmp_path, maps, settings)
    version = source.runtime_version_id()
    SourceDeploymentStore.from_settings(settings).save_deploy(
        SchemaDeployResult(
            source_name=name,
            version=version,
            dry_run=False,
            applied=True,
            create_table="",
            views=view_ddls,
        ),
        source,
    )
    return source.model_copy(update={"deployed_version": version})


def _converge(manager_client, settings: DFESettings, sources: list[Source], maps):
    return converge_source_views(
        manager_client, settings=settings, load_sources=lambda: sources, field_maps=maps
    )


def test_a_new_standard_and_a_new_default_rebuild_the_views(
    tmp_path, ch_client, manager_client, source_database, seeded_maps
):
    """A standard added as a map alone gets its view, and only the changed views move."""
    db = source_database
    source = _deployed_source(
        manager_client, db, tmp_path, seeded_maps, "people", [{}, {"standard": "cim"}]
    )
    ch_client.insert(
        f"{db}.people",
        [["ann", json.dumps({"act": {"name": "login"}})]],
        column_names=["user_name", "_json"],
    )
    assert ch_client.query(f"SELECT `user.name` FROM `{db}`.`people_ecs`").result_rows == [("ann",)]
    # Nothing differs from what was deployed.
    unchanged = _converge(manager_client, _settings(tmp_path, db, "ecs"), [source], seeded_maps)
    assert (unchanged.rebuilt, unchanged.errors) == ([], [])

    # A standard no code names, then the deployment's default moves to it.
    seeded_maps.save_map(
        FieldMap(standard="acme", mappings={"who": "user_name", "act": {"json_path": "act.name"}})
    )
    swapped = _settings(tmp_path, db, "acme")
    outcome = _converge(manager_client, swapped, [source], seeded_maps)

    assert (outcome.rebuilt, outcome.errors) == ([f"{db}.people_acme"], [])
    assert ch_client.query(f"SELECT who, act FROM `{db}`.`people_acme`").result_rows == [
        ("ann", "login")
    ]

    # A changed map rebuilds its own view and leaves the cim one.
    seeded_maps.save_map(FieldMap(standard="acme", mappings={"actor": "user_name"}))
    outcome = _converge(manager_client, swapped, [source], seeded_maps)
    assert outcome.rebuilt == [f"{db}.people_acme"]
    assert "actor" in _columns(ch_client, db, "people_acme")

    # A view the server lost comes back.
    ch_client.command(f"DROP VIEW `{db}`.`people_cim`")
    outcome = _converge(manager_client, swapped, [source], seeded_maps)
    assert outcome.rebuilt == [f"{db}.people_cim"]


def test_a_view_that_fails_or_would_replace_a_table_leaves_the_rest(
    tmp_path, ch_client, manager_client, source_database, seeded_maps
):
    db = source_database
    broken = _deployed_source(
        manager_client, db, tmp_path, seeded_maps, "broken", [{"standard": "cim"}]
    )
    fine = _deployed_source(manager_client, db, tmp_path, seeded_maps, "fine", [{}])
    seeded_maps.save_map(
        FieldMap(standard="cim", mappings={"x": {"json_path": "a", "type": "NoSuchType"}})
    )
    seeded_maps.save_map(FieldMap(standard="acme", mappings={"who": "user_name"}))
    ch_client.command(
        f"CREATE TABLE `{db}`.`taken_acme` (kept UInt8) ENGINE = ReplicatedMergeTree ORDER BY kept"
    )
    ch_client.command(f"INSERT INTO `{db}`.`taken_acme` VALUES (7)")
    taken = _deployed_source(manager_client, db, tmp_path, seeded_maps, "taken", [{}])

    outcome = _converge(
        manager_client, _settings(tmp_path, db, "acme"), [broken, taken, fine], seeded_maps
    )

    assert outcome.rebuilt == [f"{db}.fine_acme"]
    assert [error.split(":")[0] for error in outcome.errors] == ["broken cim"]
    assert _tables(ch_client, db)["taken_acme"] == "ReplicatedMergeTree"
    assert ch_client.query(f"SELECT kept FROM `{db}`.`taken_acme`").result_rows == [(7,)]
