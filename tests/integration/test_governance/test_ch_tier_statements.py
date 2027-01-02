#  Project:      dfe-engine
#  File:         tests/integration/test_governance/test_ch_tier_statements.py
#  Purpose:      What ClickHouse runs and rejects for a group's user, and how its quota counts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""ClickHouse itself holds a group's user to reading its own rows, one statement at a time."""

from collections.abc import Callable
from typing import Any

import clickhouse_connect
import httpx2
import pytest

from dfe_engine.auth.groups import Group
from dfe_engine.governance.ch.models import (
    ChTier,
    default_tiers,
    group_user_name,
    org_user_name,
)
from dfe_engine.governance.ch.reconciler import resolve_grant_databases
from dfe_engine.governance.ch.render import render_tier

from .test_ch_group_users import GroupWorld, group_world  # noqa: F401 -- a fixture

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

READONLY = 164
SYNTAX_ERROR = 62
OUTFILE_NOT_ALLOWED = 358
ACCESS_DENIED = 497
SETTING_CONSTRAINT = 452

# Rejected by the profile's readonly where a tier grants them, and by the grants where it does not.
WRITES = (
    "INSERT INTO {t} VALUES ('x', 'y')",
    "INSERT INTO {t} SELECT * FROM {t}",
    "CREATE TABLE {db}.made (a Int8) ENGINE = Memory",
    "CREATE VIEW {db}.made AS SELECT 1",
    "ALTER TABLE {t} DELETE WHERE 1",
    "ALTER TABLE {t} ADD COLUMN made Int8",
    "DELETE FROM {t} WHERE 1",
    "DROP TABLE {t}",
    "TRUNCATE TABLE {t}",
    "RENAME TABLE {t} TO {db}.made",
    "OPTIMIZE TABLE {t} FINAL",
)

# Rejected whatever the profile's readonly.
ALWAYS_REJECTED = {
    "CREATE DATABASE made": ACCESS_DENIED,
    "CREATE FUNCTION made AS x -> x": ACCESS_DENIED,
    "CREATE USER made": ACCESS_DENIED,
    "SYSTEM FLUSH LOGS": ACCESS_DENIED,
    "GRANT SELECT ON {t} TO `{user}`": ACCESS_DENIED,
    "INSERT INTO FUNCTION file('made.csv', 'CSV', 'a Int8') SELECT 1": ACCESS_DENIED,
    "INSERT INTO FUNCTION url('http://127.0.0.1:9/', 'CSV', 'a Int8') SELECT 1": ACCESS_DENIED,
    "CREATE TEMPORARY TABLE made (a Int8)": ACCESS_DENIED,
    "KILL QUERY WHERE 1": ACCESS_DENIED,
    "SELECT 1 INTO OUTFILE 'made.csv'": OUTFILE_NOT_ALLOWED,
    "SELECT 1; DROP TABLE {t}": SYNTAX_ERROR,
    "SELECT * FROM url('http://127.0.0.1:9/', 'CSV', 'a Int8')": ACCESS_DENIED,
    "SELECT * FROM s3('http://127.0.0.1:9/bucket/key', NOSIGN, 'CSV', 'a Int8')": ACCESS_DENIED,
    "SELECT * FROM file('made.csv', 'CSV', 'a Int8')": ACCESS_DENIED,
    "SELECT * FROM remote('127.0.0.1', {t})": ACCESS_DENIED,
    "SELECT * FROM clusterAllReplicas('dfe', {t})": ACCESS_DENIED,
    "SELECT * FROM executable('made.sh', 'CSV', 'a Int8')": ACCESS_DENIED,
    "SELECT * FROM mergeTreeIndex({db}, events)": ACCESS_DENIED,
    "SELECT dictGet('{db}.names', 'payload', tuple('{org_b}'))": ACCESS_DENIED,
    "SELECT * FROM system.processes": ACCESS_DENIED,
    "SELECT * FROM system.parts": ACCESS_DENIED,
    "SELECT * FROM system.users": ACCESS_DENIED,
    "SHOW CREATE USER `{user}`": ACCESS_DENIED,
    "SELECT payload FROM {t} SETTINGS SQL_current_tenant_id = '{org_b}'": SETTING_CONSTRAINT,
    "SET SQL_current_tenant_id = '{org_b}'": SETTING_CONSTRAINT,
    "SELECT 1 SETTINGS max_execution_time = 0": SETTING_CONSTRAINT,
    "SELECT 1 SETTINGS max_memory_usage = 0": SETTING_CONSTRAINT,
}

LIFTS_READONLY = {
    "SET readonly = 0": READONLY,
    "SELECT 1 SETTINGS readonly = 0": READONLY,
    "INSERT INTO {t} SETTINGS readonly = 0 VALUES ('x', 'y')": READONLY,
}

# What a reader of one org gets back, as tab-separated text.
READS = {
    "SELECT groupUniqArray(_org_id) FROM (SELECT _org_id FROM {t} "
    "SETTINGS SQL_current_tenant_id = '{org_b}')": "['{org_a}']",
    "SELECT count() FROM {t}": "3",
    "SELECT count() FROM merge('{db}', '^events$')": "3",
    "SELECT uniqExact(_org_id) FROM {t} SETTINGS optimize_trivial_count_query = 1": "1",
    "SELECT {{org:String}}": "{org_b}",
    "SELECT count() FROM {t} WHERE _org_id = {{org:String}}": "0",
    "SHOW TABLES FROM {db}": "events\nnames",
    "SELECT currentUser()": "{user}",
}

type Ask = Callable[..., tuple[int, str]]


def catalogue_tier(world: GroupWorld, name: str = "analyst_tier_3", **changes) -> ChTier:
    """One of the catalogue's tiers as the world's default, granting its database."""
    (tier,) = [tier for tier in default_tiers() if tier.name == name]
    (tier,) = resolve_grant_databases([tier], world.db)
    # Its own name, so a shared server keeps the catalogue tier it runs with.
    return tier.model_copy(update={"name": world.tier.name, "default": True, **changes})


def user_asks(params: dict[str, Any], user: str, password: str, names: dict[str, str]) -> Ask:
    """Run one statement as *user*, answering ClickHouse's error code (0 for none) and text."""
    scheme = "https" if params["secure"] else "http"

    def ask(statement: str, **query: str) -> tuple[int, str]:
        answer = httpx2.post(
            f"{scheme}://{params['host']}:{params['port']}/",
            params=query,
            content=statement.format(**names),
            headers={"X-ClickHouse-User": user, "X-ClickHouse-Key": password},
            timeout=30,
        )
        return int(answer.headers.get("X-ClickHouse-Exception-Code", "0")), answer.text.strip()

    return ask


def world_asks(world: GroupWorld, user: str, secret: str) -> Ask:
    """:func:`user_asks` for a user the reconcile made, its password read from *secret*."""
    names = {"t": world.table_fqn, "db": world.db, "user": user, "org_b": world.org_b}
    return user_asks(world.params, user, world.store.get(secret), names)


def group_asks(world: GroupWorld, group: Group) -> Ask:
    """:func:`user_asks` for *group*'s user."""
    return world_asks(world, group_user_name(group.name), f"ch/groups/{group.name}")


def org_asks(world: GroupWorld, org: str) -> Ask:
    """:func:`user_asks` for *org*'s user."""
    return world_asks(world, org_user_name(org), f"ch/orgs/{org}")


def codes(ask: Ask, statements) -> dict[str, int]:
    """ClickHouse's error code for each statement."""
    return {statement: ask(statement)[0] for statement in statements}


@pytest.fixture
def org_a_group(group_world):  # noqa: F811 -- the imported fixture
    """The world and a group pinned to its first org, not reconciled yet."""
    w = group_world
    w.client.command(
        f"CREATE DICTIONARY {w.db}.names (_org_id String, payload String) PRIMARY KEY _org_id "
        f"SOURCE(CLICKHOUSE(DB '{w.db}' TABLE 'events')) LAYOUT(COMPLEX_KEY_DIRECT())"
    )
    w.tier = catalogue_tier(w)
    return w, w.group("soc", roles=["org_viewer"], scope_org=w.org_a)


class TestStatements:
    def test_a_read_only_tier_rejects_every_write_even_where_it_is_granted(self, org_a_group):
        w, group = org_a_group
        granted = f"INSERT, ALTER, CREATE, DROP, TRUNCATE, OPTIMIZE ON {w.db}.*"
        w.tier = catalogue_tier(w, grants=[*w.tier.grants, granted])
        w.reconcile([group])

        want = dict.fromkeys(WRITES, READONLY) | LIFTS_READONLY
        assert codes(group_asks(w, group), want) == want

    def test_the_grants_alone_reject_every_write(self, org_a_group):
        w, group = org_a_group
        settings = {k: v for k, v in w.tier.settings.items() if k != "readonly"}
        w.tier = catalogue_tier(w, settings=settings)
        w.reconcile([group])

        want = dict.fromkeys(WRITES, ACCESS_DENIED) | ALWAYS_REJECTED
        assert codes(group_asks(w, group), want) == want

    def test_a_catalogue_tier_reads_its_own_org_and_nothing_else(self, org_a_group):
        w, group = org_a_group
        w.reconcile([group])
        ask = group_asks(w, group)

        want = dict.fromkeys(WRITES, ACCESS_DENIED) | ALWAYS_REJECTED | LIFTS_READONLY
        assert codes(ask, want) == want
        names = {"org_a": w.org_a, "org_b": w.org_b, "user": group_user_name(group.name)}
        params = {"param_org": w.org_b, "param_SQL_current_tenant_id": w.org_b}
        answers = {statement: ask(statement, **params) for statement in READS}
        assert answers == {s: (0, text.format(**names)) for s, text in READS.items()}


# A statement that reads no table counts towards no quota.
READ = "SELECT count() FROM {t}"
QUOTA_EXCEEDED = 201
LIMIT = 3
SPENT = [0] * LIMIT + [QUOTA_EXCEEDED]
CLIENT_KEYS = ("ada", "bob", "cyd", "dee")


def one_key(ask: Ask, key: str) -> list[int]:
    """The code of each of one read over the limit, all sent with the client key *key*."""
    return [ask(READ, quota_key=key)[0] for _ in range(LIMIT + 1)]


def many_keys(ask: Ask) -> list[int]:
    """The code of each of one read over the limit, each sent with a client key of its own."""
    return [ask(READ, quota_key=key)[0] for key in CLIENT_KEYS]


def quota_statements(client: Any, tier: ChTier) -> list[str]:
    """Both of *tier*'s quotas as ClickHouse prints them."""
    names = (tier.client_key_quota_name(), tier.quota_name())
    return [client.command(f"SHOW CREATE QUOTA `{name}`") for name in names]


class TestQuota:
    @pytest.fixture
    def limited(self, org_a_group):
        """The world with a limited tier and two groups, one pinned to an org, not reconciled yet."""
        w, soc = org_a_group
        w.tier = catalogue_tier(w, quota={"interval": "1 hour", "queries": LIMIT})
        return w, soc, w.group("ops", roles=["data_analyst"])

    def test_an_org_user_counts_by_its_name_and_a_group_user_by_client_key(self, limited):
        w, soc, ops = limited
        w.reconcile([soc, ops])
        org = org_asks(w, w.org_a)
        ask = group_asks(w, soc)

        assert many_keys(org) == SPENT
        assert org(READ)[0] == QUOTA_EXCEEDED
        assert org_asks(w, w.org_b)(READ)[0] == 0

        assert one_key(ask, "ada") == SPENT
        assert one_key(ask, "bob") == SPENT
        assert [ask(READ)[0] for _ in range(LIMIT + 1)] == SPENT
        assert group_asks(w, ops)(READ)[0] == 0

        by_name = [org_user_name(w.org_a), org_user_name(w.org_b)]
        by_client = ["ada", "bob", group_user_name(soc.name), group_user_name(ops.name)]
        usage = w.client.query(
            "SELECT quota_name, quota_key FROM system.quotas_usage "
            "WHERE quota_name IN {names:Array(String)} OR quota_key IN {keys:Array(String)}",
            parameters={
                "names": [w.tier.quota_name(), w.tier.client_key_quota_name()],
                "keys": [*by_name, *by_client],
            },
        ).result_rows
        assert sorted(usage) == sorted(
            [(w.tier.quota_name(), key) for key in by_name]
            + [(w.tier.client_key_quota_name(), key) for key in by_client]
        )

        w.reconcile([soc, ops])
        assert ask(READ, quota_key="ada")[0] == QUOTA_EXCEEDED
        assert ask(READ, quota_key="eve")[0] == 0

    def test_a_single_quota_keyed_by_client_converges_and_limits_throughout(self, limited):
        w, soc, _ = limited
        w.reconcile([soc])
        quotas = quota_statements(w.client, w.tier)
        kept = f"kept_{w.uid}"
        for statement in (
            f"DROP QUOTA `{w.tier.client_key_quota_name()}`",
            f"DROP ROLE `{w.tier.client_key_role()}`",
            f"ALTER QUOTA `{w.tier.quota_name()}` KEYED BY client_key, user_name "
            f"FOR INTERVAL 1 hour MAX queries = {LIMIT} TO `{w.tier.role()}`",
            f"CREATE ROLE `{kept}`",
            f"CREATE QUOTA `{kept}` TO `{kept}`",
        ):
            w.client.command(statement)
        try:
            for statement in render_tier(w.tier):
                w.client.command(statement)
            user = group_user_name(soc.name)
            assert w.tier.client_key_role() not in w.roles_held(user)
            assert many_keys(group_asks(w, soc)) == SPENT

            w.reconcile([soc])
            assert quota_statements(w.client, w.tier) == quotas
            assert w.tier.client_key_role() in w.roles_held(user)
            assert many_keys(group_asks(w, soc)) == [0] * len(CLIENT_KEYS)
            assert many_keys(org_asks(w, w.org_a)) == SPENT
            left = w.client.query(
                "SELECT count() FROM (SELECT name FROM system.roles UNION ALL "
                "SELECT name FROM system.quotas) WHERE name = {kept:String}",
                parameters={"kept": kept},
            ).result_rows
            assert left == [(2,)]
        finally:
            w.client.command(f"DROP QUOTA IF EXISTS `{kept}`")
            w.client.command(f"DROP ROLE IF EXISTS `{kept}`")


@pytest.mark.parametrize("two_replicas", [True, False], indirect=True, ids=["keeper", "disk"])
def test_both_quotas_hold_their_users_after_a_restart(two_replicas):
    """The quotas are read back from where the server keeps its SQL roles and users."""
    quota = {"interval": "1 hour", "queries": LIMIT}
    tier = ChTier(name="kept", grants=["SELECT ON kept.*"], quota=quota)
    client = clickhouse_connect.get_client(**two_replicas.second)
    holds = {"by_name": [tier.role()], "by_client": [tier.role(), tier.client_key_role()]}
    for statement in (
        "CREATE DATABASE kept",
        "CREATE TABLE kept.events (a Int8) ENGINE = MergeTree ORDER BY a",
        *render_tier(tier),
        *(f"CREATE USER {u} IDENTIFIED WITH plaintext_password BY 'kept'" for u in holds),
        *(f"GRANT {', '.join(roles)} TO {user}" for user, roles in holds.items()),
    ):
        client.command(statement)
    quotas = quota_statements(client, tier)
    client.close()

    two_replicas.stop_second()
    params = two_replicas.start_second()

    client = clickhouse_connect.get_client(**params)
    assert quota_statements(client, tier) == quotas
    client.close()
    by_name, by_client = (user_asks(params, u, "kept", {"t": "kept.events"}) for u in holds)
    assert many_keys(by_name) == SPENT
    assert many_keys(by_client) == [0] * len(CLIENT_KEYS)
    assert one_key(by_client, "eve") == SPENT
