#  Project:      dfe-engine
#  File:         tests/integration/test_governance/test_tenant_policy_transition.py
#  Purpose:      A table that gains or loses _org_id trades its tenant policy, live
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Real-ClickHouse proof that the tenant fence follows a table's ``_org_id``.

It covers every object of the shipped manifest that stores rows or names an org.

Both policy kinds are named for the table, so a table that gains ``_org_id``
already holds its deny policy under the name the tenant policy wants. Asserted on
the server's own ``system.row_policies`` and on what a pinned tenant user reads.
"""

import hashlib
import os
import shutil
import uuid
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.clickhouse.role_catalogue import tenant_setting
from dfe_engine.governance.ch.models import ChTier, org_user_name, tenant_policy_name, tenant_role
from dfe_engine.governance.ch.reconciler import (
    ChRbacReconciler,
    TenantFenceError,
    fence_tables,
)
from dfe_engine.governance.ch.render import render_pinned_user, render_tier
from dfe_engine.schema.phase import apply_plan
from dfe_engine.schema.plan import build_plan, core_schemas_root
from dfe_engine.schema_cache import clear_schema_caches
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import SecretsSettings, load_settings
from tests.support.clickhouse_cleanup import drop_database_and_policies

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

TABLE = "events"


def _filter(ch_client, db: str, table: str = TABLE) -> str | None:
    rows = ch_client.query(
        "SELECT select_filter FROM system.row_policies "
        "WHERE database = {db:String} AND table = {tbl:String} AND short_name = {name:String}",
        parameters={"db": db, "tbl": table, "name": tenant_policy_name(db, table)},
    ).result_rows
    return rows[0][0] if rows else None


def _rows_as(ch_params: dict, user: str, password: str, sql: str) -> Sequence[Sequence[Any]]:
    import clickhouse_connect

    client = clickhouse_connect.get_client(
        host=ch_params["host"],
        port=ch_params["port"],
        username=user,
        password=password,
        secure=ch_params["secure"],
    )
    try:
        return client.query(sql).result_rows
    finally:
        client.close()


def _count_as(ch_params: dict, user: str, password: str, table_fqn: str) -> int:
    rows = _rows_as(ch_params, user, password, f"SELECT count() FROM {table_fqn}")
    return int(rows[0][0])


@pytest.fixture
def world(ch_client, ch_params):
    """A uid-scoped database, analyst tier and org-pinned user, dropped afterwards."""
    try:
        ch_client.command("SET SQL_current_tenant_id = 'probe'")
    except Exception:
        pytest.skip("server does not allow the SQL_ custom-settings prefix")

    uid = uuid.uuid4().hex[:10]
    db = f"dfe_test_polswap_{uid}"
    tier = ChTier(name=f"polswap{uid}", kind="analyst", grants=[f"SELECT ON {db}.*"])
    user = f"dfe_test_polswap_user_{uid}"
    password = uuid.uuid4().hex

    ch_client.command(f"CREATE DATABASE {db}")
    ch_client.command(
        f"CREATE TABLE {db}.{TABLE} (payload String) ENGINE = MergeTree ORDER BY payload"
    )
    for stmt in render_tier(tier):
        ch_client.command(stmt)
    try:
        yield {"db": db, "tier": tier, "user": user, "password": password}
    finally:
        for stmt in (
            f"DROP USER IF EXISTS `{user}`",
            f"DROP ROW POLICY IF EXISTS `{tenant_policy_name(db, TABLE)}` ON `{db}`.`{TABLE}`",
            f"DROP ROLE IF EXISTS `{tier.role()}`",
            f"DROP DATABASE IF EXISTS {db}",
        ):
            try:
                ch_client.command(stmt)
            except Exception:
                pass


def _pin(ch_client, w: dict, org: str) -> None:
    pw_hash = hashlib.sha256(w["password"].encode()).hexdigest()
    for stmt in render_pinned_user(w["user"], pw_hash, tier_role=w["tier"].role(), org_ids=[org]):
        ch_client.command(stmt)


def test_a_table_that_gains_org_id_trades_its_deny_policy_for_the_tenant_one(
    ch_client, ch_params, world
):
    db = world["db"]
    fence_tables(ch_client, tiers=[world["tier"]], database=db)
    assert _filter(ch_client, db) == "0"

    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    ch_client.command(
        f"INSERT INTO {db}.{TABLE} (payload, _org_id) VALUES ('a1', 'orga'), ('a2', 'orga'), "
        "('b1', 'orgb')"
    )
    _pin(ch_client, world, "orga")
    table_fqn = f"{db}.{TABLE}"
    assert _count_as(ch_params, world["user"], world["password"], table_fqn) == 0

    fence_tables(ch_client, tiers=[world["tier"]], database=db)

    assert "_org_id" in (_filter(ch_client, db) or "")
    assert _count_as(ch_params, world["user"], world["password"], table_fqn) == 2


def test_a_table_that_loses_org_id_is_denied_again(ch_client, ch_params, world):
    db = world["db"]
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    fence_tables(ch_client, tiers=[world["tier"]], database=db)
    assert "_org_id" in (_filter(ch_client, db) or "")

    ch_client.command(f"ALTER TABLE {db}.{TABLE} DROP COLUMN _org_id")
    fence_tables(ch_client, tiers=[world["tier"]], database=db)

    assert _filter(ch_client, db) == "0"


def test_a_deploy_fences_its_own_table_and_any_left_open(ch_client, world):
    """The table with a policy is not rewritten, so its filter stays as it was set."""
    db, tier = world["db"], world["tier"]
    fence_tables(ch_client, tiers=[tier], database=db)
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    for table in ("deployed", "left_open"):
        ch_client.command(
            f"CREATE TABLE {db}.{table} (_org_id String) ENGINE = MergeTree ORDER BY _org_id"
        )

    fence_tables(ch_client, tiers=[tier], database=db, tables=["deployed"], with_unfenced=True)

    filters = {t: _filter(ch_client, db, t) for t in (TABLE, "deployed", "left_open")}
    assert filters[TABLE] == "0"
    assert all("_org_id" in (filters[t] or "") for t in ("deployed", "left_open"))


def test_the_fence_leaves_a_database_no_tier_grants_alone(ch_client, world):
    """A server shared with other deployments keeps their tables' policies as they were."""
    db = world["db"]
    other = f"{db}_other"
    ch_client.command(f"CREATE DATABASE {other}")
    ch_client.command(
        f"CREATE TABLE {other}.{TABLE} (payload String, _org_id String) "
        "ENGINE = MergeTree ORDER BY payload"
    )
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    try:
        fence_tables(ch_client, tiers=[world["tier"]], database=db)

        assert "_org_id" in (_filter(ch_client, db) or "")
        assert _filter(ch_client, other) is None
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {other}")


@pytest.mark.parametrize("target", ["TO", "own storage"])
def test_a_materialised_view_is_fenced_as_its_table_is(ch_client, ch_params, world, target):
    db, tier = world["db"], world["tier"]
    ch_client.command(f"CREATE TABLE {db}.target AS {db}.{TABLE}")
    into = f"TO {db}.target" if target == "TO" else "ENGINE = MergeTree ORDER BY payload"
    ch_client.command(
        f"CREATE MATERIALIZED VIEW {db}.copied {into} AS SELECT payload FROM {db}.{TABLE}"
    )
    fence_tables(ch_client, tiers=[tier], database=db)
    ch_client.command(f"INSERT INTO {db}.{TABLE} VALUES ('a'), ('b')")
    _pin(ch_client, world, "orga")

    stored = ch_client.query(
        "SELECT name FROM system.tables WHERE database = {db:String} AND name LIKE '.inner%'",
        parameters={"db": db},
    ).result_rows
    assert len(stored) == (target != "TO")
    for name in ("copied", *(row[0] for row in stored)):
        assert _filter(ch_client, db, name) == "0"
        table_fqn = f"{db}.`{name}`"
        assert _count_as(ch_params, world["user"], world["password"], table_fqn) == 0
        assert ch_client.query(f"SELECT count() FROM {table_fqn}").result_rows == [(2,)]


@pytest.mark.parametrize("security", ["DEFINER", "NONE"])
@pytest.mark.parametrize("by_org", [True, False], ids=["org column", "no org column"])
def test_a_view_that_reads_past_its_callers_policy_is_fenced(
    ch_client, ch_params, world, security, by_org
):
    db = world["db"]
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    ch_client.command(f"INSERT INTO {db}.{TABLE} VALUES ('a1', 'orga'), ('b1', 'orgb')")
    columns = "payload, _org_id" if by_org else "payload"
    reads = f"AS SELECT {columns} FROM {db}.{TABLE}"
    ch_client.command(f"CREATE VIEW {db}.past SQL SECURITY {security} {reads}")
    ch_client.command(f"CREATE VIEW {db}.through SQL SECURITY INVOKER {reads}")
    fence_tables(ch_client, tiers=[world["tier"]], database=db)
    _pin(ch_client, world, "orga")

    seen = {
        view: _rows_as(
            ch_params, world["user"], world["password"], f"SELECT payload FROM {db}.{view}"
        )
        for view in ("past", "through")
    }

    own = [("a1",)]
    assert {view: list(map(tuple, rows)) for view, rows in seen.items()} == {
        "past": own if by_org else [],
        "through": own,
    }
    assert ch_client.query(f"SELECT count() FROM {db}.past").result_rows == [(2,)]


class _Watched:
    """The admin client, calling ``check`` with each statement once it has run.

    The reconciler catches what a statement raises, so a failed check is kept in ``lost``.
    """

    def __init__(self, client, check) -> None:
        self._client = client
        self._check = check
        self.lost: list[tuple[str, Exception]] = []

    def query(self, *args, **kwargs):
        return self._client.query(*args, **kwargs)

    def command(self, stmt, *args, **kwargs):
        done = self._client.command(stmt, *args, **kwargs)
        try:
            self._check(stmt)
        except Exception as exc:
            self.lost.append((stmt, exc))
            raise
        return done


@pytest.fixture
def rename_tenant(tmp_path, monkeypatch):
    """Rename the tenant ``role`` or ``setting`` in a copy of the shipped tree, as an operator does."""
    root = tmp_path / "schemas"
    shutil.copytree(core_schemas_root(), root)
    path = root / "roles" / "clickhouse.yaml"
    monkeypatch.setenv("DFE_ENGINE_SCHEMAS_DIR", str(root))

    def rename(key: str, name: str) -> None:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        document["versions"][document["current"]]["tenant"][key] = name
        path.write_text(yaml.safe_dump(document), encoding="utf-8", newline="\n")
        clear_schema_caches()

    clear_schema_caches()
    yield rename
    clear_schema_caches()


@pytest.mark.parametrize("deployed", [False, True], ids=["reconcile", "deploy first"])
def test_an_org_user_stays_fenced_after_every_statement_of_a_role_rename(
    ch_client, ch_params, world, tmp_path, rename_tenant, deployed
):
    db, tier = world["db"], world["tier"]
    renamed = "dfe_test_renamed_role"
    ch_client.command(f"CREATE TABLE {db}.ops (payload String) ENGINE = MergeTree ORDER BY payload")
    ch_client.command(f"INSERT INTO {db}.ops VALUES ('x')")
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    ch_client.command(
        f"INSERT INTO {db}.{TABLE} VALUES ('a1', 'orga'), ('a2', 'orga'), ('b1', 'orgb')"
    )
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    org = SimpleNamespace(name="orga", org_ids=["orga"])
    user = org_user_name("orga")

    def reconcile(client) -> None:
        ChRbacReconciler(client, secrets_store=store, database=db).reconcile(
            tiers=[tier], service_roles=[], orgs=[org], bindings=[]
        )

    def reads() -> list[int]:
        password = store.get("ch/orgs/orga")
        return [_count_as(ch_params, user, password, f"{db}.{t}") for t in (TABLE, "ops")]

    first = tenant_role()
    try:
        reconcile(ch_client)
        assert reads() == [2, 0]

        for role in (renamed, first):
            rename_tenant("role", role)
            seen: list[tuple[str, list[int]]] = []
            watched = _Watched(ch_client, lambda stmt, seen=seen: seen.append((stmt, reads())))
            if deployed:
                fence_tables(watched, tiers=[tier], database=db)
            reconcile(watched)

            assert watched.lost == []
            assert [step for step in seen if step[1] != [2, 0]] == []
            assert len(seen) > 6
            named = ch_client.query(
                "SELECT DISTINCT apply_to_list FROM system.row_policies "
                "WHERE database = {db:String}",
                parameters={"db": db},
            ).result_rows
            assert [list(row[0]) for row in named] == [[role]]
            roles = {r[0] for r in ch_client.query("SELECT name FROM system.roles").result_rows}
            assert roles & {first, renamed} == {role}
    finally:
        ch_client.command(f"DROP USER IF EXISTS `{user}`")
        ch_client.command(f"DROP ROLE IF EXISTS {renamed}")


def test_a_renamed_tenant_setting_never_lets_an_org_user_name_its_own_orgs(
    ch_client, ch_params, world, tmp_path, rename_tenant
):
    """The user sets the new name itself on every read, after each statement of every run."""
    db, tier = world["db"], world["tier"]
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    rows = "VALUES ('a1', 'orga'), ('a2', 'orga'), ('b1', 'orgb')"
    ch_client.command(f"INSERT INTO {db}.{TABLE} {rows}")
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    org = SimpleNamespace(name="orga", org_ids=["orga"])
    user = org_user_name("orga")

    leaving = SimpleNamespace(name="leaving", org_ids=["leaving"])

    def reconcile(client, *others) -> list[str]:
        reconciler = ChRbacReconciler(client, secrets_store=store, database=db)
        return reconciler.reconcile(
            tiers=[tier], service_roles=[], orgs=[org, *others], bindings=[]
        ).errors

    def reads(table: str, chosen: str = "") -> int:
        password = store.get("ch/orgs/orga")
        using = f" SETTINGS {chosen} = 'orga,orgb'" if chosen else ""
        try:
            return _count_as(ch_params, user, password, f"{db}.{table}{using}")
        except DatabaseError:
            return 0

    seen: list[tuple[str, str, int]] = []
    new = "SQL_dfe_test_renamed"
    watched = _Watched(
        ch_client,
        lambda stmt: seen.extend(
            (stmt, table, reads(table, new)) for table in tables if reads(table, new) > 2
        ),
    )
    tables = [TABLE]
    former = tenant_setting()
    try:
        assert reconcile(ch_client, leaving) == []
        rename_tenant("setting", new)
        ch_client.command(f"CREATE TABLE {db}.fresh AS {db}.{TABLE}")
        ch_client.command(f"INSERT INTO {db}.fresh {rows}")

        with pytest.raises(TenantFenceError, match=former):
            fence_tables(watched, tiers=[tier], database=db, tables=["fresh"])
        tables.append("fresh")
        (refusal,) = reconcile(watched)
        assert former in refusal
        assert new in refusal
        users = {r[0] for r in ch_client.query("SELECT name FROM system.users").result_rows}
        assert users & {user, org_user_name("leaving")} == {user}
        assert [reads(TABLE), reads("fresh"), reads(TABLE, new)] == [2, 0, 2]

        rename_tenant("setting", former)
        assert reconcile(watched) == []
        assert [reads(TABLE), reads("fresh")] == [2, 2]

        rename_tenant("setting", new)
        ch_client.command(f"DROP USER `{user}`")
        assert reconcile(watched) == []
        assert [reads(TABLE), reads("fresh"), reads(TABLE, new)] == [2, 2, 0]
        assert watched.lost == []
        assert seen == []
    finally:
        ch_client.command(f"DROP USER IF EXISTS `{user}`, `{org_user_name('leaving')}`")


@pytest.mark.parametrize("shared_role", [False, True], ids=["another role", "this role"])
def test_a_deploy_waits_only_for_users_holding_its_own_tenant_role(ch_client, world, shared_role):
    """Another deployment on the server has its own tenant setting and users pinned under it."""
    db = world["db"]
    other, user = f"{db}_other", f"{world['user']}_other"
    role = tenant_role() if shared_role else f"{other}_role"
    setting = "SQL_dfe_test_other_setting"
    policy = f"`{tenant_policy_name(other, TABLE)}` ON `{other}`.`{TABLE}`"
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    ch_client.command(f"CREATE DATABASE {other}")
    try:
        for stmt in (
            f"CREATE TABLE {other}.{TABLE} (_org_id String) ENGINE = MergeTree ORDER BY _org_id",
            f"CREATE ROLE IF NOT EXISTS `{role}`",
            f"CREATE USER `{user}` IDENTIFIED WITH no_password SETTINGS {setting} = 'orgz' READONLY",
            f"GRANT `{role}` TO `{user}`",
            f"CREATE ROW POLICY {policy} FOR SELECT "
            f"USING has(splitByChar(',', getSetting('{setting}')), _org_id) TO `{role}`",
        ):
            ch_client.command(stmt)
        if shared_role:
            with pytest.raises(TenantFenceError, match=setting):
                fence_tables(ch_client, tiers=[world["tier"]], database=db)
        else:
            fence_tables(ch_client, tiers=[world["tier"]], database=db)
        assert ("_org_id" in (_filter(ch_client, db) or "")) is not shared_role
    finally:
        ch_client.command(f"DROP USER IF EXISTS `{user}`")
        ch_client.command(f"DROP ROW POLICY IF EXISTS {policy}")
        if not shared_role:
            ch_client.command(f"DROP ROLE IF EXISTS `{role}`")
        ch_client.command(f"DROP DATABASE IF EXISTS {other}")


def test_the_fence_covers_every_shipped_object_that_holds_rows(ch_client, tmp_path, monkeypatch):
    """A plain view that names no org reads through to tables that hold their own policy."""
    db = f"dfe_test_shipped_{uuid.uuid4().hex[:10]}"
    # Neither the checkout's .env nor what conftest loaded from it may reach the plan.
    monkeypatch.chdir(tmp_path)
    for name in [key for key in os.environ if key.startswith("DFE_ENGINE_")]:
        if name not in ("DFE_ENGINE_ENV", "DFE_ENGINE_AUTH_ENABLED"):
            monkeypatch.delenv(name)
    settings = load_settings().model_copy(deep=True)
    settings.clickhouse.data_database = db
    tier = ChTier(name="shipped", kind="analyst", grants=[f"SELECT ON {db}.*"])
    try:
        report = apply_plan(ch_client, build_plan(settings=settings))
        assert not report.refused, [outcome.describe() for outcome in report.refused]
        fence_tables(ch_client, tiers=[tier], database=db)

        shipped = ch_client.query(
            "SELECT name, engine, name IN (SELECT table FROM system.columns "
            "WHERE database = {db:String} AND name = '_org_id') "
            "FROM system.tables WHERE database = {db:String}",
            parameters={"db": db},
        ).result_rows
        fenced = {name for name, _, _ in shipped if _filter(ch_client, db, name) is not None}
    finally:
        drop_database_and_policies(ch_client, db)

    due = {name for name, engine, by_org in shipped if by_org or engine != "View"}
    assert fenced == due
    assert "MaterializedView" in {engine for _, engine, _ in shipped}
    assert len({name for name in due if name.startswith("usage_")}) > 4


def test_a_refused_policy_keeps_a_new_user_pinned_under_the_setting_it_reads(
    ch_client, ch_params, world, tmp_path, rename_tenant
):
    db, tier = world["db"], world["tier"]
    ch_client.command(f"ALTER TABLE {db}.{TABLE} ADD COLUMN _org_id String")
    rows = "VALUES ('a1', 'orga'), ('a2', 'orga'), ('b1', 'orgb')"
    ch_client.command(f"INSERT INTO {db}.{TABLE} {rows}")
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    org = SimpleNamespace(name="orga", org_ids=["orga"])
    user = org_user_name("orga")

    class _RefusesPolicy:
        def query(self, *args, **kwargs):
            return ch_client.query(*args, **kwargs)

        def command(self, stmt, *args, **kwargs):
            if stmt.startswith("ALTER ROW POLICY") and f"`{TABLE}`" in stmt:
                raise RuntimeError("refused")
            return ch_client.command(stmt, *args, **kwargs)

    def reconcile(client) -> list[str]:
        reconciler = ChRbacReconciler(client, secrets_store=store, database=db)
        return reconciler.reconcile(tiers=[tier], service_roles=[], orgs=[org], bindings=[]).errors

    def reads(chosen: str = "") -> int:
        password = store.get("ch/orgs/orga")
        using = f" SETTINGS {chosen} = 'orga,orgb'" if chosen else ""
        try:
            return _count_as(ch_params, user, password, f"{db}.{TABLE}{using}")
        except DatabaseError:
            return 0

    former = tenant_setting()
    new = "SQL_dfe_test_renamed"
    try:
        assert reconcile(ch_client) == []
        rename_tenant("setting", new)
        ch_client.command(f"DROP USER `{user}`")

        assert reconcile(_RefusesPolicy())
        assert [reads(), reads(former)] == [2, 0]

        assert reconcile(ch_client) == []
        assert [reads(), reads(new)] == [2, 0]
    finally:
        ch_client.command(f"DROP USER IF EXISTS `{user}`")
