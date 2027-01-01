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
import threading
from pathlib import Path
from types import SimpleNamespace

import clickhouse_connect
import dfe_schemas
import pytest
from dfe_schemas.clickhouse import PlatformProbe

from dfe_engine.api.v1 import sources as sources_api
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.fieldmap.remap_view import (
    RemapColumn,
    RemapViewDefinition,
    build_remap_view_ddl,
)
from dfe_engine.governance.ch import reconciler
from dfe_engine.governance.ch.bootstrap import TENANT_ISOLATION_ENV
from dfe_engine.governance.ch.models import ChTier, org_user_name, tenant_policy_name
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
from dfe_engine.schema.schema_loader import resolve_registry_path
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import (
    ClickHouseSettings,
    DFESettings,
    FieldMapSettings,
    SchemasSettings,
    SecretsSettings,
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
from dfe_engine.source.registry import SourceNotFoundError
from dfe_engine.source.view_converge import converge_source_views
from dfe_engine.yaml_utils import yaml_dump, yaml_load
from tests.support.present import present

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
    store = SourceDeploymentStore.from_settings(settings)
    columns = SchemaBuilderV2(schemas_base_dir=tmp_path).load_columns_for_source_version(
        source, source_version=version
    )
    store.save_live_views(
        source, version, applied=view_ddls, columns=[column.name for column in columns]
    )
    store.save_deploy(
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


def _registry(sources: list[Source]):
    """What the converge and a deploy ask of the source registry, with no site writing."""
    by_name = {source.source: source for source in sources}

    def get_source(name: str) -> Source:
        if name not in by_name:
            raise SourceNotFoundError(name)
        return by_name[name]

    return SimpleNamespace(
        get_source=get_source,
        is_core=lambda _name: False,
        refuse_bound_deploy=lambda _source, _version: None,
    )


def _converge(manager_client, settings: DFESettings, sources: list[Source], maps, **kwargs):
    return converge_source_views(
        manager_client, settings=settings, registry=_registry(sources), field_maps=maps, **kwargs
    )


def _next_version(source: Source, view: dict) -> Source:
    """The source with a version 1.1.0 whose one view also carries *view*'s fields."""
    snap = source.versions[source.current]
    changed = snap.views[0].model_copy(update=view)
    later = snap.model_copy(update={"views": [changed]})
    return source.model_copy(
        update={"versions": {**source.versions, "1.1.0": later}, "current": "1.1.0"}
    )


def _as_a_deploy(monkeypatch, manager_client, maps) -> None:
    """Point the deploy endpoint's ClickHouse and field maps at the test's."""
    manager = SimpleNamespace(get_clickhouse_client=lambda: manager_client)
    monkeypatch.setattr(ClickHouseManager, "get_instance", lambda *_a, **_k: manager)
    monkeypatch.setattr(sources_api, "get_field_map_registry_optional", lambda: maps)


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

    ch_client.command(f"CREATE VIEW `{db}`.`people_ocsf` AS SELECT 1 AS kept")
    # A standard no code names, then the deployment's default moves to it.
    seeded_maps.save_map(
        FieldMap(standard="acme", mappings={"who": "user_name", "act": {"json_path": "act.name"}})
    )
    swapped = _settings(tmp_path, db, "acme")
    outcome = _converge(manager_client, swapped, [source], seeded_maps)

    assert (outcome.rebuilt, outcome.errors) == ([f"{db}.people_acme"], [])
    # The old default's view goes. The one the source names, and one made by hand, stay.
    assert outcome.dropped == [f"{db}.people_ecs"]
    assert {"people_acme", "people_cim", "people_ocsf"} <= set(_tables(ch_client, db))
    assert "people_ecs" not in _tables(ch_client, db)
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
    assert sorted(outcome.dropped) == [f"{db}.fine_ecs", f"{db}.taken_ecs"]
    assert [error.split(":")[0] for error in outcome.errors] == ["broken cim"]
    assert outcome.skipped == [f"{db}.taken_acme: a table has that name"]
    # A view that no longer renders for a fault keeps the last one that did.
    assert _tables(ch_client, db)["broken_cim"] == "View"
    assert _tables(ch_client, db)["taken_acme"] == "ReplicatedMergeTree"
    assert ch_client.query(f"SELECT kept FROM `{db}`.`taken_acme`").result_rows == [(7,)]


def test_a_view_with_nothing_left_to_render_is_dropped_but_never_a_table(
    tmp_path, ch_client, manager_client, source_database, seeded_maps
):
    db = source_database
    seeded_maps.save_map(FieldMap(standard="acme", mappings={"who": "user_name"}))
    source = _deployed_source(
        manager_client, db, tmp_path, seeded_maps, "people", [{"standard": "acme"}, {}]
    )
    settings = _settings(tmp_path, db, "ecs")

    # A default with no map is a misconfigured setting, so nothing goes.
    outcome = _converge(manager_client, _settings(tmp_path, db, "ecss"), [source], seeded_maps)
    assert (outcome.dropped, len(outcome.errors)) == ([], 1)
    assert {"people_acme", "people_ecs"} <= set(_tables(ch_client, db))

    # A table has taken the default view's name since.
    ch_client.command(f"DROP VIEW `{db}`.`people_ecs`")
    ch_client.command(
        f"CREATE TABLE `{db}`.`people_ecs` (kept UInt8) ENGINE = ReplicatedMergeTree ORDER BY kept"
    )
    seeded_maps.save_map(FieldMap(standard="acme", mappings={"who": "no_such_column"}))
    version = source.runtime_version_id()
    bare = source.versions[version].model_copy(
        update={"views": [source.versions[version].views[0]]}
    )
    outcome = _converge(
        manager_client,
        settings,
        [source.model_copy(update={"versions": {version: bare}})],
        seeded_maps,
    )

    assert (outcome.dropped, outcome.errors) == ([f"{db}.people_acme"], [])
    assert _tables(ch_client, db)["people_ecs"] == "ReplicatedMergeTree"
    assert "people_acme" not in _tables(ch_client, db)
    document = present(SourceDeploymentStore.from_settings(settings).load_deploy_document("people"))
    assert document.live_views == {}
    assert document.versions[version].views == {}
    assert document.deployed_version == version


def test_a_converge_after_a_deploys_ddl_reads_the_version_it_applied(
    tmp_path, ch_client, manager_client, source_database, seeded_maps, monkeypatch
):
    """The deploy record lands after the topics and apps, so the DDL records its views."""
    db = source_database
    first = _deployed_source(
        manager_client, db, tmp_path, seeded_maps, "people", [{"standard": "ecs"}]
    )
    second = _next_version(first, {"custom_mappings": {"who": "user_name"}})
    settings = _settings(tmp_path, db, "ecs")
    _as_a_deploy(monkeypatch, manager_client, seeded_maps)

    # The DDL half of a deploy. Its record is not saved yet, and the source still says 1.0.0.
    sources_api._apply_source_schema("people", _registry([second]), settings, None, False)
    seeded_maps.save_map(FieldMap(standard="ecs", mappings={"person": "user_name"}))
    outcome = _converge(manager_client, settings, [second], seeded_maps)

    assert (outcome.rebuilt, outcome.errors) == ([f"{db}.people_ecs"], [])
    assert {"who", "person"} <= _columns(ch_client, db, "people_ecs")


def test_a_deploy_cannot_land_between_a_converges_read_and_its_ddl(
    tmp_path, ch_client, manager_client, source_database, seeded_maps, monkeypatch
):
    db = source_database
    first = _deployed_source(
        manager_client, db, tmp_path, seeded_maps, "people", [{"standard": "ecs"}]
    )
    second = _next_version(first, {"custom_mappings": {"who": "user_name"}})
    settings = _settings(tmp_path, db, "ecs")
    _as_a_deploy(monkeypatch, manager_client, seeded_maps)
    seeded_maps.save_map(FieldMap(standard="ecs", mappings={"person": "user_name"}))
    turn = threading.Lock()

    def in_turn(work):
        with turn:
            work()

    def deploy():
        with turn:
            sources_api._apply_source_schema("people", _registry([second]), settings, None, False)

    deploying = threading.Thread(target=deploy)
    render = SchemaBuilderV2.build_view_ddls

    def deploy_arrives_then_render(self, *args, **kwargs):
        if deploying.ident is None:
            deploying.start()
            deploying.join(3)
        return render(self, *args, **kwargs)

    monkeypatch.setattr(SchemaBuilderV2, "build_view_ddls", deploy_arrives_then_render)
    outcome = _converge(manager_client, settings, [first], seeded_maps, in_turn=in_turn)
    deploying.join(60)

    assert outcome.errors == []
    assert {"who", "person"} <= _columns(ch_client, db, "people_ecs")


def test_two_views_the_new_default_puts_on_one_standard_are_both_left(
    tmp_path, ch_client, manager_client, source_database, seeded_maps
):
    db = source_database
    source = _deployed_source(
        manager_client, db, tmp_path, seeded_maps, "people", [{}, {"standard": "cim"}]
    )
    before = _columns(ch_client, db, "people_cim")

    outcome = _converge(manager_client, _settings(tmp_path, db, "cim"), [source], seeded_maps)

    assert (outcome.rebuilt, outcome.dropped, outcome.errors) == ([], [], [])
    assert len(outcome.skipped) == 1
    assert "views[0] (the default) and views[1] (cim)" in outcome.skipped[0]
    assert _columns(ch_client, db, "people_cim") == before
    assert "people_ecs" in _tables(ch_client, db)


def test_a_schema_file_moving_on_since_the_deploy_changes_no_view_and_a_new_view_is_fenced(
    tmp_path, ch_client, manager_client, source_database, seeded_maps, monkeypatch
):
    db = source_database
    source = _deployed_source(manager_client, db, tmp_path, seeded_maps, "people", [{}])
    settings = _settings(tmp_path, db, "ecs")
    fenced: list[list[str]] = []
    monkeypatch.setattr(
        reconciler, "fence_tables", lambda _client, **kwargs: fenced.append(kwargs["tables"])
    )

    yaml_dump({"columns": [{"name": "renamed", "type": "string"}]}, tmp_path / "people.yaml")
    outcome = _converge(manager_client, settings, [source], seeded_maps)

    assert (outcome.rebuilt, outcome.dropped) == ([], [])
    assert "user.name" in _columns(ch_client, db, "people_ecs")
    assert fenced == []

    ch_client.command(f"DROP VIEW `{db}`.`people_ecs`")
    _converge(manager_client, settings, [source], seeded_maps)

    assert fenced == [["people", "people_ecs"]]


@pytest.mark.parametrize("made_for", ["a_new_map", "a_lost_view"])
def test_a_view_whose_fence_failed_is_made_and_fenced_by_the_next_pass(
    tmp_path, ch_client, manager_client, source_database, seeded_maps, monkeypatch, made_for
):
    db = source_database
    source = _deployed_source(manager_client, db, tmp_path, seeded_maps, "people", [{}])
    settings = _settings(tmp_path, db, "ecs")
    if made_for == "a_new_map":
        seeded_maps.save_map(FieldMap(standard="ecs", mappings={"person": "user_name"}))
    else:
        ch_client.command(f"DROP VIEW {db}.people_ecs")
    answers = [reconciler.TenantFenceError("refused"), 1]

    def fence(_client, **_kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(reconciler, "fence_tables", fence)
    passes = [_converge(manager_client, settings, [source], seeded_maps) for _ in range(3)]

    assert [bool(done.errors) for done in passes] == [True, False, False]
    assert [done.rebuilt for done in passes] == [[f"{db}.people_ecs"]] * 2 + [[]]


def test_a_refused_fence_leaves_a_view_made_where_orgs_are_not_isolated(
    tmp_path, ch_client, manager_client, source_database, seeded_maps, monkeypatch
):
    db = source_database
    source = _deployed_source(manager_client, db, tmp_path, seeded_maps, "people", [{}])
    seeded_maps.save_map(FieldMap(standard="ecs", mappings={"person": "user_name"}))

    def fence(_client, **_kwargs):
        raise reconciler.TenantFenceError("refused")

    monkeypatch.setattr(reconciler, "fence_tables", fence)
    monkeypatch.setenv(TENANT_ISOLATION_ENV, "false")
    settings = _settings(tmp_path, db, "ecs")
    passes = [_converge(manager_client, settings, [source], seeded_maps) for _ in range(2)]

    assert [(done.errors, done.rebuilt) for done in passes] == [
        ([], [f"{db}.people_ecs"]),
        ([], []),
    ]


@pytest.mark.own_clickhouse
def test_an_org_reads_its_own_rows_alone_while_a_converge_makes_each_view(
    tmp_path,
    ch_client,
    manager_client,
    ch_params,
    source_database,
    seeded_maps,
    monkeypatch,
    request,
):
    """Read as the org after every statement: a view made first, one made again, one replaced."""
    db = source_database
    names = {standard: f"people_{standard}" for standard in ("ecs", "cim", "sigma")}
    views = [{"standard": standard} for standard in names]
    source = _deployed_source(manager_client, db, tmp_path, seeded_maps, "people", views)
    settings = _settings(tmp_path, db, "ecs")
    ch_client.insert(
        f"{db}.people",
        [["ann", "orga"], ["bob", "orgb"]],
        column_names=["user_name", "_org_id"],
    )
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    tier = ChTier(name="viewreader", kind="analyst", grants=[f"SELECT ON {db}.*"])
    org = SimpleNamespace(name="orga", org_ids=["orga"])
    for left in (f"USER IF EXISTS `{org_user_name('orga')}`", f"ROLE IF EXISTS `{tier.role()}`"):
        request.addfinalizer(lambda left=left: ch_client.command(f"DROP {left}"))
    minted = reconciler.ChRbacReconciler(ch_client, secrets_store=store, database=db)
    assert minted.reconcile(tiers=[tier], service_roles=[], orgs=[org], bindings=[]).errors == []
    reader = clickhouse_connect.get_client(
        host=ch_params["host"],
        port=ch_params["port"],
        username=org_user_name("orga"),
        password=store.get("ch/orgs/orga"),
        secure=ch_params["secure"],
    )

    def orgs_read(view: str) -> list[str]:
        """Each org the org user's own SQL finds in the view, or none while it isn't there."""
        if view not in _tables(ch_client, db):
            return []
        sql = f"SELECT DISTINCT _org_id FROM `{db}`.`{view}` WHERE _org_id != '' ORDER BY _org_id"
        return [row[0] for row in reader.query(sql).result_rows]

    def fenced() -> set[str]:
        rows = ch_client.query(
            "SELECT table FROM system.row_policies "
            "WHERE database = {db:String} AND select_filter LIKE '%_org_id%'",
            parameters={"db": db},
        ).result_rows
        return {row[0] for row in rows} & set(names.values())

    seen: list[tuple[str, list[str]]] = []
    raw = manager_client._client
    run = raw.command

    def checked(statement, *args, **kwargs):
        done = run(statement, *args, **kwargs)
        seen.extend((str(statement), orgs_read(view)) for view in names.values())
        return done

    try:
        assert fenced() == set(names.values())
        assert [orgs_read(view) for view in names.values()] == [["orga"]] * len(names)
        ecs = tenant_policy_name(db, names["ecs"])
        ch_client.command(f"DROP VIEW `{db}`.`{names['ecs']}`")
        ch_client.command(f"DROP ROW POLICY `{ecs}` ON `{db}`.`{names['ecs']}`")
        ch_client.command(f"DROP VIEW `{db}`.`{names['cim']}`")
        assert fenced() == {names["cim"], names["sigma"]}
        seeded_maps.save_map(FieldMap(standard="sigma", mappings={"Who": "user_name"}))
        monkeypatch.setattr(raw, "command", checked)

        outcome = _converge(manager_client, settings, [source], seeded_maps)

        assert outcome.errors == []
        assert sorted(outcome.rebuilt) == sorted(f"{db}.{view}" for view in names.values())
        assert any("CREATE OR REPLACE VIEW" in statement for statement, _ in seen)
        assert [step for step in seen if step[1] not in ([], ["orga"])] == []
        assert fenced() == set(names.values())
        assert [orgs_read(view) for view in names.values()] == [["orga"]] * len(names)
        assert reader.query(f"SELECT Who FROM `{db}`.`people_sigma`").result_rows == [("ann",)]
        owned = f"SELECT count() FROM `{db}`.`people_ecs` WHERE _org_id = 'orgb'"
        assert reader.query(owned).result_rows == [(0,)]
        assert ch_client.query(owned).result_rows == [(1,)]
    finally:
        reader.close()
