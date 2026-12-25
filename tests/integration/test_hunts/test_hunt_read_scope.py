#  Project:      dfe-engine
#  File:         tests/integration/test_hunts/test_hunt_read_scope.py
#  Purpose:      A rule's text never changes which orgs or which window a hunt reads
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Every statement that runs a rule beside its orgs and window, on real ClickHouse.

The rule guard refuses each condition in ``SCOPE_TEXT``, so these statements are built
without it, and the orgs and the window hold by the statement alone.
"""

import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import NamedTuple

import pytest

from dfe_engine.api.v1 import rulesV2
from dfe_engine.clickhouse.errors import parse_code, unknown_identifier
from dfe_engine.governance.ch.models import tenant_policy_name
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.checkpoint import predicate
from dfe_engine.hunts.hunt_output import HuntResultSchema, matching_rows, row_alias
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement
from dfe_engine.hunts.rule_compiler import UNSEEN_TOKEN, WINDOW_TOKEN, _count_sql
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from dfe_engine.hunts.rule_guard import preview_sql, refuse_rule_condition
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.run_status import read_hunt_executions
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.schedule import latest_fire
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.settings import DFESettings
from tests.support.caller_conditions import ORDINARY_SCOPE_TEXT, SCOPE_TEXT

pytest.importorskip("clickhouse_connect")
from clickhouse_connect.driver.exceptions import ClickHouseError

# The run's shared server is an older ClickHouse than the one deployed.
pytestmark = pytest.mark.own_clickhouse

OWN = ["own"]
BOTH = ["other", "own"]


class Hunted(NamedTuple):
    """A database, and a one-hour window holding each org's first row and neither's old one."""

    database: str
    start: int

    @property
    def end(self) -> int:
        """When the window ends."""
        return self.start + 3600

    @property
    def loaded(self) -> int:
        """When each org's in-window row loaded."""
        return self.start + 60


@pytest.fixture
def hunted(ch_client):
    """A database whose ``main`` has an in-window and an old row for each of two orgs."""
    # The preview counts back from now, so a start read as the file loads is stale in a long run.
    start = int(time.time()) - 1800
    database = f"dfe_read_scope_{uuid.uuid4().hex[:8]}"
    ch_client.command(f"CREATE DATABASE `{database}`")
    ch_client.command(
        f"CREATE TABLE `{database}`.main (_timestamp_load DateTime64(3), _timestamp DateTime64(3),"
        " _org_id LowCardinality(String), _uuid Nullable(UUID) DEFAULT generateUUIDv7(), _json JSON,"
        " host String, host_upper String MATERIALIZED upper(host), host_lower String ALIAS lower(host),"
        " dfe_row_name String DEFAULT 'web')"
        " ENGINE = MergeTree ORDER BY (_timestamp_load, _timestamp, _org_id)"
    )
    for org in BOTH:
        for loaded in (start + 60, start - 86_400):
            ch_client.command(
                f"INSERT INTO `{database}`.main (_timestamp_load, _timestamp, _org_id, _json, host)"
                f" VALUES ({loaded}, {loaded}, '{org}', '{{\"org\":\"{org}\"}}', 'web')"
            )
    ch_client.command(
        f"CREATE TABLE `{database}`.no_org (_timestamp_load DateTime64(3), _timestamp DateTime64(3),"
        " _uuid UUID, _json JSON, host String) ENGINE = MergeTree ORDER BY host"
    )
    yield Hunted(database, start)
    ch_client.command(f"DROP DATABASE IF EXISTS `{database}` SYNC")


def _filled(hunted: Hunted, sql: str, where: str) -> str:
    window = predicate(hunted.start, hunted.end, row=row_alias(where))
    return sql.replace(WINDOW_TOKEN, window).replace(UNSEEN_TOKEN, "1")


def _insert_rows(client, hunted: Hunted, where: str, tenant_ids) -> list[tuple]:
    """The org, both times and the record of each row the hunt's INSERT would write."""
    database = hunted.database
    schema = HuntResultSchema()
    insert = schema.build_insert_select(
        target_db=database,
        target_table="detection",
        source_db=database,
        source_table="main",
        where_clause=where,
        rule_id="r1",
        rule_name="r1",
        hunt_name="h1",
        severity="high",
        timestamp_placeholder=WINDOW_TOKEN,
        tenant_ids=tenant_ids,
        unseen_condition=UNSEEN_TOKEN,
    )
    select = _filled(hunted, insert[insert.index("SELECT\n") :], where)
    names = ("_org_id", "_timestamp_load", "_timestamp", "_json")
    at = [schema.insert_columns().index(name) + 1 for name in names]
    org, loaded, stamped, record = (f"tupleElement(line, {position})" for position in at)
    return sorted(
        client.query(
            f"SELECT toString({org}), toUnixTimestamp({loaded}),"
            f" toUnixTimestamp({stamped}), toString({record}.org)"
            f" FROM (SELECT tuple(*) AS line FROM ({select}))"
        ).result_rows
    )


def _other_reads(client, hunted: Hunted, where: str, tenant_ids) -> tuple[int, int, list[str]]:
    """What the cap's count and the preview say the rule matched, and the on-demand run's orgs."""
    database = hunted.database
    counted = client.query(_filled(hunted, _count_sql(database, "main", where, tenant_ids), where))
    preview = preview_sql(database, "main", "_timestamp_load", where, 60, tenant_ids=tenant_ids)
    window = predicate(hunted.start, hunted.end, row=row_alias(where))
    run = matching_rows(database, "main", ("*",), where, window, tenant_ids=tenant_ids)
    orgs = f"SELECT toString(tupleElement(line, 3)) FROM (SELECT tuple(*) AS line FROM {run})"
    return (
        counted.result_rows[0][0],
        client.query(preview).result_rows[0][1],
        sorted(org for (org,) in client.query(orgs).result_rows),
    )


def test_a_rules_text_changes_neither_the_orgs_nor_the_window_read(ch_client, hunted):
    seen, expected = {}, {}
    for name, text in (SCOPE_TEXT | ORDINARY_SCOPE_TEXT).items():
        where = text.replace("{db}", hunted.database)
        for tenant_ids in (OWN, BOTH):
            key = f"{name}, held to {len(tenant_ids)}"
            seen[key] = (
                _insert_rows(ch_client, hunted, where, tenant_ids),
                _other_reads(ch_client, hunted, where, tenant_ids),
            )
            rows = [(org, hunted.loaded, hunted.loaded, org) for org in tenant_ids]
            expected[key] = (rows, (len(rows), len(rows), tenant_ids))

    assert seen == expected


@pytest.mark.parametrize(
    ("kind", "value"),
    [("Tuple(_org_id String)", "tuple('own')"), ("JSON(_org_id String)", '\'{"_org_id":"own"}\'')],
    ids=["tuple", "json"],
)
def test_a_source_column_named_like_the_row_alias_changes_nothing(ch_client, hunted, kind, value):
    where = "host = 'web'"
    # The nearest name the engine lets a column take: it refuses one with a space.
    column = row_alias(where).replace(" ", "_")
    ch_client.command(
        f"ALTER TABLE `{hunted.database}`.main ADD COLUMN {column} {kind} DEFAULT {value}"
    )

    assert _insert_rows(ch_client, hunted, where, OWN) == [
        ("own", hunted.loaded, hunted.loaded, "own")
    ]
    assert _other_reads(ch_client, hunted, where, OWN) == (1, 1, OWN)


@pytest.mark.parametrize("name", ORDINARY_SCOPE_TEXT)
def test_an_ordinary_condition_is_accepted(hunted, name):
    where = ORDINARY_SCOPE_TEXT[name].replace("{db}", hunted.database)

    assert refuse_rule_condition(where, lookup_databases=[hunted.database]) is None


def test_a_table_with_no_org_column_is_named_when_the_rule_is_saved(ch_client, hunted):
    errors = RuleCreationService(ch_client=ch_client).validate_sql(
        f"SELECT * FROM {hunted.database}.no_org WHERE host = 'web'"
    )

    assert [error.message for error in errors] == [
        "`_org_id` is not a column of this source's table. "
        "A hunt reads only its own orgs' rows, so its source needs that column."
    ]
    with pytest.raises(ClickHouseError) as raised:
        ch_client.query(
            preview_sql(
                hunted.database, "no_org", "_timestamp_load", "host = 'web'", 60, tenant_ids=OWN
            )
        )
    assert unknown_identifier(raised.value) == "_org_id"


# A condition ClickHouse fails on the other org's record, the code it fails with, and a
# record of the caller's own that it reads.
UNREADABLE = {
    "text": ("toUInt8(ifNull(_raw, '0')) = 1", 6, "1"),
    "argument": ("parseTimeDelta(_raw) = 1", 36, "1s"),
    "date": ("parseDateTime(_raw, 'x') = now()", 41, "x"),
    "type": ("stringToH3(_raw) = 1", 43, "89184926cc3ffff"),
    "syntax": ("formatQuery(_raw) = 'x'", 62, "SELECT 1"),
    "number": ("parseReadableSize(_raw) = 1", 72, "1 B"),
    "pattern": ("match(_raw, _raw)", 427, "x"),
}
HELD_BACK = "(held-back"


def _hunt_error(client, database: str, where: str, hunt: str, now: int) -> str:
    """What the executions list shows for a hunt whose rule ClickHouse fails."""
    insert = HuntResultSchema().build_insert_select(
        target_db=database,
        target_table="detection",
        source_db=database,
        source_table="main",
        where_clause=where,
        rule_id="r1",
        rule_name="r1",
        hunt_name=hunt,
        severity="high",
        timestamp_placeholder=WINDOW_TOKEN,
        tenant_ids=OWN,
        unseen_condition=UNSEEN_TOKEN,
    )
    statement = HuntStatement(
        sql=insert,
        rule_id="r1",
        source=(database, "main"),
        target=(database, "detection"),
        where_clause=where,
        row=row_alias(where),
    )
    spec = HuntSpec(hunt_id=hunt, interval_seconds=600, tenant_ids=OWN, queries=[statement])
    coord = ChCoordinator(client, database=database, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    assert HuntRunner(coord, HuntWorker(client, coord), {hunt: spec}, cap=4).tick(now) == 0
    [execution] = read_hunt_executions(client, database, hunt, limit=10, offset=0)[0]
    return execution.error


@pytest.mark.parametrize("name", UNREADABLE)
def test_an_error_holds_no_value_from_another_orgs_row(
    ch_client, hunt_client, dfe_db, monkeypatch, name
):
    """With the table's row policy gone, the engine's own answer still holds none."""
    where, code, own = UNREADABLE[name]
    now, hunt = int(time.time()), f"h_{uuid.uuid4().hex[:8]}"
    ch_client.command(f"DROP ROW POLICY {tenant_policy_name(dfe_db, 'main')} ON {dfe_db}.main")
    loaded = datetime.fromtimestamp(latest_fire(hunt, 600, now) - 60, UTC)
    # A wide part with a long org id has ClickHouse read both rows in the same order each time.
    ch_client.command(
        f"ALTER TABLE {dfe_db}.main MODIFY SETTING"
        " min_bytes_for_wide_part = 0, min_rows_for_wide_part = 0"
    )
    ch_client.insert(
        f"{dfe_db}.main",
        [[loaded, loaded, "own", own], [loaded, loaded, secrets.token_hex(200), HELD_BACK]],
        column_names=["_timestamp_load", "_timestamp", "_org_id", "_raw"],
    )
    rule = Rule(rule_id="r1", name="r1", where_clause=where, source_db=dfe_db, source_table="main")
    service = RuleCreationService(ch_client=hunt_client)
    monkeypatch.setattr(rulesV2, "_rule_service", lambda _settings: service)
    monkeypatch.setattr(rulesV2, "_source_read", lambda *_args: (dfe_db, "main", ""))

    # ClickHouse's own text does hold it, so its absence below is the engine's doing.
    with pytest.raises(ClickHouseError, match="held-back") as raised:
        ch_client.query(preview_sql(dfe_db, "main", "_timestamp_load", where, 60, tenant_ids=OWN))
    assert parse_code(raised.value) == code

    ran = rulesV2._run_stored_rule(
        name="r1",
        source_name="main",
        cost_window_minutes=60,
        tenant_ids=OWN,
        settings=DFESettings(env="test"),
        registry=None,
        sources=None,
        schemas=None,
        rule=rule,
    )
    told = {
        "run": ran.model_dump_json(),
        "preview": service._preview_volume(rule, 60, OWN).model_dump_json(),
        "execution": _hunt_error(hunt_client, dfe_db, where, hunt, now),
    }

    assert {place: "held-back" in text for place, text in told.items()} == dict.fromkeys(
        told, False
    )
    assert {place: f"(code {code})" in text for place, text in told.items()} == dict.fromkeys(
        told, True
    )


@pytest.mark.parametrize(
    "where",
    [
        "parseTimeDelta(_org_id) = 1",
        "stringToH3(_org_id) = 1",
        "parseTimeDelta(_partition_value.1) = 1",
        r"parseTimeDelta(`\x5fpartition_value`.1) = 1",
    ],
)
def test_a_save_holds_no_value_from_the_tables_keys(ch_client, dfe_db, where):
    ch_client.command(
        f"CREATE TABLE {dfe_db}.keyed (_org_id String) ENGINE = MergeTree"
        " PARTITION BY _org_id ORDER BY _org_id"
    )
    ch_client.command(f"INSERT INTO {dfe_db}.keyed VALUES ('held-back')")

    # ClickHouse's own text does hold it, so its absence below is the engine's doing.
    with pytest.raises(ClickHouseError, match="held-back"):
        ch_client.command(f"EXPLAIN PLAN SELECT _org_id FROM {dfe_db}.keyed WHERE {where}")
    errors = RuleCreationService(ch_client=ch_client).validate_sql(
        f"SELECT * FROM {dfe_db}.keyed WHERE {where}"
    )

    assert "held-back" not in str(errors)


def test_a_save_still_says_why_a_condition_cannot_run(ch_client, dfe_db):
    [error] = RuleCreationService(ch_client=ch_client).validate_sql(
        f"SELECT * FROM {dfe_db}.main WHERE lower(_raw, _raw) = 'x'"
    )

    assert "lower" in error.message
    assert "(NUMBER_OF_ARGUMENTS_DOESNT_MATCH)" in error.message
