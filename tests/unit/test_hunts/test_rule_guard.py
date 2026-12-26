"""Rule guards: a rule that matches every event, and the bands a measured volume falls in."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from dfe_engine.clickhouse.role_catalogue import tenant_setting
from dfe_engine.hunts.rule_guard import (
    VolumeBand,
    VolumeMeasure,
    match_everything,
    preview_settings,
    preview_sql,
    refuse_condition_escape,
    refuse_offbox_calls,
    refuse_rule_condition,
    volume_verdict,
)
from dfe_engine.hunts.rule_rewriter import RuleRewriter
from dfe_engine.settings import DetectionGuardSettings, load_settings
from tests.support.caller_conditions import ACCEPTED, ALIASED, REFUSED, SCOPE_TEXT, UNALIASED
from tests.support.hunt_sql import matched_rows

FIXTURE = Path(__file__).parents[2] / "fixtures" / "hdx_sanitizer" / "rendered_views.json"
RENDERED = [c for c in json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"] if "clean_sql" in c]

MATCH_EVERYTHING = [
    "1=1",
    "'a'='a'",
    "x = 1 OR 1=1",
    "1",
    "NOT 0",
    "true",
    "2 > 1",
    "notEmpty(_json) = 1",
    "notEmpty(_json)",
    "(notEmpty(toString(`_json`)) = 1)",
    "_json IS NOT NULL",
    "isNotNull(_json)",
    "_json <> ''",
    "_json != ''",
    "NOT isNull(_uuid)",
    "NOT empty(_json)",
    "empty(_json) = 0",
    "length(_json) > 0",
    "_timestamp IS NOT NULL",
    "notEmpty(assumeNotNull(_json)) != 0",
    "(notEmpty(_json) = 1) AND (_timestamp_load IS NOT NULL)",
    "notEmpty(_json) = 1 AND 1 = 1",
    "notEmpty(_json) = 1 OR severity = 'high'",
    "main._json IS NOT NULL",
]

NARROWS = [
    "_json.a = 1",
    "severity != 'x'",
    "toString(`_json`.`a`) = 'x'",
    "notEmpty(toString(`_json`.`user`.`name`)) = 1",
    "notEmpty(_json) = 1 AND severity = 'high'",
    "_json._uuid IS NOT NULL",
    "hasToken(lower(_json), lower('certutil'))",
    "notEmpty(_json) = 0",
    "NOT (notEmpty(_json) = 1)",
    "_json IS NULL",
    "x = x",
    "0",
    "_source = 'winlogbeat'",
    "notEmpty(_raw) = 1",
    "length(_json) > 5",
]


@pytest.mark.parametrize("where", MATCH_EVERYTHING)
def test_a_condition_that_is_true_for_every_event_is_named(where):
    message = match_everything(where, "dfe.main")

    assert message is not None
    assert message.startswith("This rule matches every event in dfe.main: ")
    assert message.endswith("Add a condition that narrows it.")


@pytest.mark.parametrize("where", NARROWS)
def test_a_condition_that_narrows_is_left_alone(where):
    assert match_everything(where, "dfe.main") is None


# -- a condition that reads outside the row -------------------------------------

# One per family, as the rule author would write it into the detection WHERE.
OFFBOX_CONDITIONS = {
    "url": "url('http://203.0.113.9/leak', 'LineAsString') = 1",
    "s3": "s3('https://203.0.113.9/bucket/key', 'CSV') = 1",
    "file": "file('hostname') LIKE '%a%'",
    "remote": "remote('203.0.113.9', system.users) = 1",
    "dictionary": "dictGet('tenants', 'name', toUInt64(1)) = 'acme'",
    "ai": "aiFilter(toString(_json), 'is it bad') = 1",
    "globalIn": "globalIn(_source, dfe.main)",
    "in": "in(_source, dfe.main)",
    "in after NOT": "severity = 'high' AND NOT in(_source, dfe.main)",
    "nested in a permitted call": "length(aiEmbed(toString(_json))) > 0",
    "beside a real condition": "severity = 'high' AND url('http://203.0.113.9/') = 1",
    "after a column named as a command": "system = 1 AND url('http://203.0.113.9/') = 1",
}


@pytest.mark.parametrize("where", OFFBOX_CONDITIONS.values(), ids=list(OFFBOX_CONDITIONS))
def test_a_condition_that_reads_outside_the_row_is_refused(where):
    message = refuse_offbox_calls(where)

    assert message is not None
    assert message.startswith("A rule's detection condition may not call ")


@pytest.mark.parametrize("where", NARROWS)
def test_a_condition_over_the_row_is_not_refused(where):
    assert refuse_offbox_calls(where) is None


def test_an_empty_condition_has_nothing_to_refuse():
    assert refuse_offbox_calls("  ") is None


@pytest.mark.parametrize(
    "where",
    [
        "_source IN (SELECT ioc FROM threat.iocs)",
        "_source GLOBAL NOT IN (SELECT ioc FROM threat.iocs)",
        "severity IN ('high', 'critical')",
    ],
)
def test_a_condition_using_the_in_operator_is_not_refused(where):
    assert refuse_offbox_calls(where) is None


# -- a condition that reads another table ---------------------------------------

# ClickHouse reads each of these from another table: a lone name after IN is a
# table, bracketed or not, unless a column of that name shadows it.
READS_ANOTHER_TABLE = {
    "in subquery": "_source IN (SELECT ioc FROM threat.iocs)",
    "global not in subquery": "_source GLOBAL NOT IN (SELECT ioc FROM threat.iocs)",
    "exists": "EXISTS (SELECT 1 FROM dfe.main WHERE _org_id = 'globex')",
    "scalar subquery": "severity = (SELECT any(severity) FROM dfe.main)",
    "lower-case select": "_source in (select ioc from threat.iocs)",
    "in table": "_source IN threat.iocs",
    "in bare table": "_source IN iocs",
    "in bracketed table": "_source IN (threat.iocs)",
    "in doubly bracketed table": "_source IN ((iocs))",
    "in table whose name reads as a number": "_source IN (threat.1e5)",
    "in table whose name reads as hex": "_source IN (threat.0x1f)",
    "in quoted table": "_source NOT IN (`threat`.`ioc-list`)",
    "in keyword-named table": "_source IN (default.iocs)",
    "after a column named as a command": "show = 1 AND _source IN (SELECT ioc FROM threat.iocs)",
}

# Each of these reads only its own row.
STAYS_IN_THE_ROW = [
    "severity IN ('high', 'critical')",
    "severity NOT IN ('low')",
    "port IN (22, 3389)",
    "lower(severity) IN (lower('HIGH'), 'critical')",
    "msg = 'IN threat.iocs' -- SELECT in a comment",
    "msg = 'select * from x'",
    "`select` = 1",
    "system = 1 AND severity IN ('high')",
]


@pytest.mark.parametrize("where", READS_ANOTHER_TABLE.values(), ids=list(READS_ANOTHER_TABLE))
def test_a_condition_reading_another_table_is_refused(where):
    message = refuse_condition_escape(where)

    assert message is not None
    assert message.startswith("A rule's detection condition may not ")


@pytest.mark.parametrize("where", STAYS_IN_THE_ROW)
def test_a_condition_over_its_own_row_is_not_refused(where):
    assert refuse_condition_escape(where) is None
    assert refuse_rule_condition(where) is None


@pytest.mark.parametrize("where", REFUSED.values(), ids=list(REFUSED))
def test_a_condition_clickhouse_could_read_differently_is_refused(where):
    message = refuse_rule_condition(where)

    assert message is not None
    assert message.startswith("A rule's detection condition ")
    assert refuse_rule_condition(where, lookup_databases=("threat",)) == message


@pytest.mark.parametrize("where", ACCEPTED.values(), ids=list(ACCEPTED))
def test_a_condition_read_one_way_is_not_refused(where):
    assert refuse_rule_condition(where) is None
    assert refuse_rule_condition(where, lookup_databases=("ref",)) is None


@pytest.mark.parametrize("where", (SCOPE_TEXT | ALIASED).values(), ids=list(SCOPE_TEXT | ALIASED))
def test_a_condition_that_names_a_value_is_refused(where):
    message = refuse_rule_condition(where, lookup_databases=("ref",))

    assert message is not None
    assert "may not name a value with an alias (" in message
    assert message.endswith("write the value out wherever the condition uses it")


@pytest.mark.parametrize("where", UNALIASED.values(), ids=list(UNALIASED))
def test_a_word_after_a_value_that_is_no_alias_is_not_refused(where):
    assert refuse_rule_condition(where, lookup_databases=("ref",)) is None


@pytest.mark.parametrize("placeholder", ["{window}", "{unseen}"])
@pytest.mark.parametrize("where", ["host = '%s'", "%s AND host = 'web'", "host = 'web' -- %s"])
def test_a_condition_holding_a_placeholder_the_hunt_fills_in_is_refused(where, placeholder):
    message = refuse_rule_condition(where % placeholder)

    assert message is not None
    assert f"may not hold {placeholder}, which the hunt fills in" in message


def test_the_rule_condition_check_refuses_an_offbox_call_first():
    message = refuse_rule_condition("in(_source, dfe.main)")

    assert message is not None
    assert "may not call in()" in message


# -- a condition that carries settings --------------------------------------------

CHANGES_A_SETTING = {
    "after the condition": "host = 'web' SETTINGS max_threads = 1",
    "lower case": "host = 'web' settings max_threads = 1",
    "in a lookup": "host IN (SELECT ioc FROM threat.iocs SETTINGS max_threads = 1)",
    "in a lookup's condition": (
        "host IN (SELECT ioc FROM threat.iocs WHERE (kind = 'ip' SETTINGS max_threads = 1))"
    ),
    "with no value": "host IN (SELECT ioc FROM threat.iocs SETTINGS final)",
    "a quoted setting": "host = 'web' SETTINGS `max_threads` = 1",
}
NAMES_THE_TENANT_SETTING = {
    "read": f"getSetting('{tenant_setting()}') = 'acme'",
    "read in another case": f"getSetting('{tenant_setting().lower()}') = 'acme'",
    "a name": f"{tenant_setting()} = 'acme'",
    "a quoted name": f"`{tenant_setting()}` = 'acme'",
}


@pytest.mark.parametrize("lookups", [(), ("threat",)], ids=["no-lookups", "lookups"])
@pytest.mark.parametrize(
    ("where", "named"),
    [
        *(pytest.param(sql, "SETTINGS", id=name) for name, sql in CHANGES_A_SETTING.items()),
        *(
            pytest.param(sql, tenant_setting(), id=name)
            for name, sql in NAMES_THE_TENANT_SETTING.items()
        ),
    ],
)
def test_a_condition_may_not_carry_settings_whatever_else_it_holds(where, named, lookups):
    message = refuse_rule_condition(where, lookup_databases=lookups)

    assert message is not None
    assert message.startswith(f"A rule's detection condition may not use {named}")


@pytest.mark.parametrize(
    "where",
    [
        "settings = 1",
        "host = 'web' AND settings IN ('a')",
        "settings IS NOT NULL",
        "NOT settings",
        "settings.theme = 'dark'",
        "_json.settings.theme = 'dark'",
        "_json.settings = 1 AND _json.os.settings LIKE '%x%'",
        "msg = 'SETTINGS x = 1' -- SETTINGS y = 1",
        f"msg LIKE '%{tenant_setting()}%'",
        "length(settings) > 1",
        "settings::String = 'x'",
    ],
)
def test_a_field_called_settings_is_still_a_field(where):
    assert refuse_rule_condition(where) is None
    assert refuse_rule_condition(where, lookup_databases=("threat",)) is None


# -- a lookup in a shared reference database -------------------------------------

LOOKUPS = ("threat",)

# Each reads only tables of a listed database, which carries no org's rows.
LISTED_LOOKUPS = {
    "in subquery": "_source IN (SELECT ioc FROM threat.iocs)",
    "not in subquery with a filter": (
        "_source NOT IN (SELECT ioc FROM threat.iocs WHERE kind = 'domain')"
    ),
    "global not in subquery": "_source GLOBAL NOT IN (SELECT ioc FROM threat.iocs)",
    "lower-case select": "_source in (select ioc from threat.iocs)",
    "quoted names": '_source IN (SELECT ioc FROM `threat`."iocs")',
    "a call in the select list": "lower(_source) IN (SELECT lower(ioc) FROM threat.iocs)",
    "a FROM inside a call": "_source IN (SELECT trim(BOTH ' ' FROM ioc) FROM threat.iocs)",
    "a lookup inside a lookup": (
        "_source IN (SELECT ioc FROM threat.iocs WHERE feed IN (SELECT name FROM threat.feeds))"
    ),
    "in table": "_source IN threat.iocs",
    "in bracketed table": "_source IN (threat.iocs)",
    "not in doubly bracketed table": "_source NOT IN ((threat.iocs))",
    "beside a real condition": "severity = 'high' AND _source IN threat.iocs",
}

# Each reads, or could read, a database the list does not name.
UNLISTED_LOOKUPS = {
    "subquery on the data database": "_source IN (SELECT _source FROM dfe.main)",
    "table in the data database": "_source IN dfe.main",
    "bracketed table in the data database": "_source IN (dfe.main)",
    "unqualified subquery table": "_source IN (SELECT ioc FROM iocs)",
    "unqualified table": "_source IN iocs",
    "union into the data database": (
        "_source IN (SELECT ioc FROM threat.iocs UNION ALL SELECT _source FROM dfe.main)"
    ),
    "union after a filter": (
        "_source IN (SELECT ioc FROM threat.iocs WHERE 1 UNION ALL SELECT _source FROM dfe.main)"
    ),
    "a clause after the filter": "_source IN (SELECT ioc FROM threat.iocs WHERE 1 LIMIT 5)",
    "join": "_source IN (SELECT ioc FROM threat.iocs JOIN dfe.main USING (ioc))",
    "aliased join": (
        "_source IN (SELECT i.ioc FROM threat.iocs AS i JOIN dfe.main AS m ON i.ioc = m._source)"
    ),
    "comma join": "_source IN (SELECT ioc FROM threat.iocs, dfe.main)",
    "subquery in FROM": "_source IN (SELECT ioc FROM (SELECT _source AS ioc FROM dfe.main))",
    "FROM before SELECT": "_source IN (FROM dfe.main SELECT _source)",
    "WITH": "_source IN (WITH t AS (SELECT _source FROM dfe.main) SELECT * FROM t)",
    "unlisted subquery inside a lookup": (
        "_source IN (SELECT ioc FROM threat.iocs WHERE ioc IN (SELECT _source FROM dfe.main))"
    ),
    "unlisted table inside a lookup": (
        "_source IN (SELECT ioc FROM threat.iocs WHERE ioc IN dfe.main)"
    ),
    "SETTINGS": "_source IN (SELECT ioc FROM threat.iocs SETTINGS max_threads = 1)",
    "FINAL": "_source IN (SELECT ioc FROM threat.iocs FINAL)",
    "scalar subquery": "severity = (SELECT any(severity) FROM threat.iocs)",
    "exists": "EXISTS (SELECT 1 FROM threat.iocs)",
    "doubly bracketed subquery": "_source IN ((SELECT ioc FROM threat.iocs))",
    "escaped database name": "_source IN `\\x74hreat`.iocs",
    "string spelling the database": "_source IN ($$threat$$.iocs)",
    "a three-part name": "_source IN threat.iocs.ioc",
    "closes the bracket it runs in": "_source IN (SELECT ioc FROM threat.iocs WHERE 1) OR (1 = 1",
    "a query without SELECT in the filter": (
        "_source IN (SELECT ioc FROM threat.iocs WHERE EXISTS(FROM dfe.main WHERE severity = 'x'))"
    ),
    "a query without SELECT in the select list": (
        "_source IN (SELECT (FROM dfe.main LIMIT 1) FROM threat.iocs)"
    ),
    "a query without SELECT on a listed database": "EXISTS(FROM threat.iocs WHERE ioc = 'x')",
}


@pytest.mark.parametrize("where", LISTED_LOOKUPS.values(), ids=list(LISTED_LOOKUPS))
def test_a_lookup_in_a_listed_database_is_not_refused(where):
    assert refuse_condition_escape(where, lookup_databases=LOOKUPS) is None
    assert refuse_rule_condition(where, lookup_databases=LOOKUPS) is None


@pytest.mark.parametrize("where", LISTED_LOOKUPS.values(), ids=list(LISTED_LOOKUPS))
def test_a_lookup_is_refused_when_no_database_is_listed(where):
    message = refuse_condition_escape(where)

    assert message is not None
    assert message.startswith("A rule's detection condition may not ")


@pytest.mark.parametrize("where", UNLISTED_LOOKUPS.values(), ids=list(UNLISTED_LOOKUPS))
def test_a_lookup_past_the_listed_databases_is_refused(where):
    message = refuse_rule_condition(where, lookup_databases=LOOKUPS)

    assert message is not None
    assert message.startswith("A rule's detection condition ")


def test_the_refusal_names_the_database_and_the_list():
    message = refuse_condition_escape(
        "_source IN (SELECT _source FROM dfe.main)", lookup_databases=("threat", "geo")
    )

    assert message is not None
    assert "dfe" in message
    assert "threat, geo" in message


@pytest.mark.parametrize("where", STAYS_IN_THE_ROW)
def test_a_condition_over_its_own_row_still_passes_with_lookups_listed(where):
    assert refuse_rule_condition(where, lookup_databases=LOOKUPS) is None


# -- a condition that picks its own orgs ------------------------------------------

NAMES_THE_ORG_COLUMN = {
    "the column": "_org_id = 'acme'",
    "in back quotes": "`_org_id` = 'acme'",
    "in double quotes": "\"_org_id\" = 'acme'",
    "in a call": "host = 'web' AND lower(_org_id) = 'acme'",
    "of the table": "main._org_id = 'acme'",
    "of the table in its database": "dfe.`main`._org_id = 'acme'",
    "in a list of columns": "COLUMNS(host, _org_id) = 'acme'",
    "in a pattern of columns": "columns('^_org') = 'acme'",
    "in a pattern of the table's columns": "main.COLUMNS('_id$') = 'acme'",
    "in every column": "toString(tuple(*)) LIKE '%acme%'",
    "in every column of the table": "concat(main.*) LIKE '%acme%'",
    "looked up": "_org_id IN (SELECT ioc FROM threat.iocs)",
    "in a lookup": "host IN (SELECT ioc FROM threat.iocs WHERE owner = _org_id)",
}


@pytest.mark.parametrize("where", NAMES_THE_ORG_COLUMN.values(), ids=list(NAMES_THE_ORG_COLUMN))
def test_a_condition_may_not_pick_the_orgs_it_reads(where):
    message = refuse_rule_condition(where, lookup_databases=("threat",))

    assert message is not None
    assert message.startswith("A rule's detection condition may not name _org_id")
    assert message.endswith("take it out and name the orgs in the hunt's customers")


@pytest.mark.parametrize(
    "where",
    [
        "_json._org_id = 'acme'",
        "_json.cloud.`_org_id` = 'acme'",
        "msg LIKE '%_org_id%' -- _org_id",
        "_org_id_hint = 'acme'",
        "port * 2 = 44 AND (port + 1) * 2 > 3 AND 2 * port > 1",
        "columns = 1 AND _json.columns = 2",
        "host IN (SELECT * FROM threat.iocs)",
    ],
)
def test_a_condition_that_leaves_the_orgs_alone_is_not_refused(where):
    assert refuse_rule_condition(where, lookup_databases=("threat",)) is None


def test_a_presence_check_names_the_column_every_event_has():
    assert match_everything("notEmpty(_json) = 1", "dfe.main") == (
        "This rule matches every event in dfe.main: its condition is true whenever "
        "_json is present, and every event has it. Add a condition that narrows it."
    )


def test_two_presence_checks_name_both_columns():
    message = match_everything("_json IS NOT NULL AND _uuid IS NOT NULL", "dfe.main")

    assert message is not None
    assert "_json and _uuid are present, and every event has them" in message


def test_a_tautology_says_it_is_always_true():
    assert match_everything("1 = 1", "dfe.main") == (
        "This rule matches every event in dfe.main: its condition is always true. "
        "Add a condition that narrows it."
    )


@pytest.mark.parametrize("where", ["", "   ", "((", "x = = 1"])
def test_an_empty_or_unreadable_condition_is_not_this_guards_call(where):
    assert match_everything(where, "dfe.main") is None


@pytest.mark.parametrize("case", RENDERED, ids=[c["name"] for c in RENDERED])
def test_no_rendered_hyperdx_view_with_a_filter_is_refused(case):
    where = RuleRewriter().parse_user_sql(case["clean_sql"]).where_clause

    assert match_everything(where, "dfe.main") is None


# -- volume bands -------------------------------------------------------------

GUARD = DetectionGuardSettings()


def _day(matched: int, total: int = 1_000_000) -> VolumeMeasure:
    """A measure over a whole day, so the projection is the match count itself."""
    return VolumeMeasure(window_minutes=1440, total=total, matched=matched)


@pytest.mark.parametrize(
    ("matched", "band"),
    [
        (0, VolumeBand.OK),
        (150, VolumeBand.OK),
        (151, VolumeBand.GUIDANCE),
        (300, VolumeBand.GUIDANCE),
        (301, VolumeBand.WARN),
        (10_000, VolumeBand.WARN),
        (10_001, VolumeBand.PLAINLY_BAD),
    ],
)
def test_projected_alerts_a_day_fall_in_the_decided_bands(matched, band):
    got, warnings = volume_verdict(_day(matched), GUARD, "dfe.main")

    assert got is band
    assert bool(warnings) is (band is not VolumeBand.OK)


def test_each_band_says_how_many_alerts_a_day():
    _, guidance = volume_verdict(_day(200), GUARD, "dfe.main")
    _, warn = volume_verdict(_day(5_000), GUARD, "dfe.main")
    _, bad = volume_verdict(_day(20_000), GUARD, "dfe.main")

    assert guidance == [
        "Over the last 1440 minutes this rule matched 200 of 1,000,000 events in "
        "dfe.main, about 200 alerts a day, more than one analyst typically reviews."
    ]
    assert warn[0].endswith("about 5,000 alerts a day. Consider narrowing it.")
    assert bad[0].endswith(
        "about 20,000 alerts a day, far more than a team can review. Narrow it before it runs."
    )


def test_the_window_projects_to_a_day():
    measure = VolumeMeasure(window_minutes=60, total=5_000, matched=25)

    assert measure.per_day == 600
    assert volume_verdict(measure, GUARD, "dfe.main")[0] is VolumeBand.WARN


def test_half_the_traffic_over_the_ack_line_is_plainly_bad():
    band, warnings = volume_verdict(_day(600, total=1_000), GUARD, "dfe.main")

    assert band is VolumeBand.PLAINLY_BAD
    assert warnings[1] == (
        "That is 60% of all events in dfe.main. Check the condition narrows it to what you meant."
    )


def test_half_the_traffic_under_the_ack_line_is_a_note_not_a_block():
    # Three days at 200 matches a day: over half the traffic, under the ack line.
    measure = VolumeMeasure(window_minutes=4320, total=1_000, matched=600)

    band, warnings = volume_verdict(measure, GUARD, "dfe.main")

    assert measure.per_day == 200
    assert band is VolumeBand.GUIDANCE
    assert len(warnings) == 2


def test_a_tenth_of_the_traffic_adds_a_note_even_at_a_low_volume():
    band, warnings = volume_verdict(_day(100, total=1_000), GUARD, "dfe.main")

    assert band is VolumeBand.GUIDANCE
    assert warnings == [
        "That is 10% of all events in dfe.main. Check the condition narrows it to what you meant."
    ]


def test_the_share_is_ignored_in_a_thin_window():
    band, warnings = volume_verdict(_day(100, total=999), GUARD, "dfe.main")

    assert band is VolumeBand.OK
    assert warnings == []


def test_an_empty_window_is_unmeasured_not_quiet():
    band, warnings = volume_verdict(VolumeMeasure(60, 0, 0), GUARD, "dfe.main")

    assert band is VolumeBand.UNMEASURED
    assert warnings == [
        "No events reached dfe.main in the last 60 minutes, so this rule's alert "
        "volume could not be measured."
    ]


# -- the preview query ----------------------------------------------------------


@pytest.mark.parametrize("tenant_ids", [None, ["acme-1", "o'b"]], ids=["every org", "two orgs"])
def test_the_preview_counts_the_window_and_the_matches_under_its_own_names(tenant_ids):
    where = "severity = 'high'"

    sql = preview_sql("dfe", "main", "_timestamp_load", where, 60, tenant_ids=tenant_ids)

    window = "`_timestamp_load` >= now() - INTERVAL 60 MINUTE"
    fence = "_org_id IN ('acme-1', 'o''b')"
    total = f"{window} AND {fence}" if tenant_ids else window
    held = [f".{window}", f".{fence}"] if tenant_ids else [f".{window}"]
    # The matches come from the subquery the hunt runner reads, outside both aliases' scope.
    assert sql == (
        "SELECT\n"
        f"    (SELECT count() FROM `dfe`.`main` WHERE {total}) AS dfe_total,\n"
        "    count() AS dfe_matched\n"
        f"FROM (\n{matched_rows('`dfe`.`main`', ['_timestamp_load'], held, where)}"
    )


def test_a_preview_held_to_no_org_is_refused_rather_than_run():
    with pytest.raises(ValueError, match="no org"):
        preview_sql("dfe", "main", "_timestamp_load", "severity = 'high'", 60, tenant_ids=[])


def test_the_preview_throws_at_its_bounds_rather_than_breaking_off():
    settings = preview_settings(DetectionGuardSettings(preview_timeout_seconds=2.5))

    assert settings == {
        "max_execution_time": 2.5,
        "timeout_overflow_mode": "throw",
        "max_rows_to_read": 50_000_000,
        "read_overflow_mode": "throw",
        "readonly": 1,
    }


def test_the_preview_runs_read_only_so_clickhouse_refuses_a_read_through_url():
    assert preview_settings(DetectionGuardSettings())["readonly"] == 1


# -- settings -------------------------------------------------------------------


def test_the_shipped_thresholds_are_the_decided_ones():
    assert GUARD.model_dump() == {
        "enabled": True,
        "preview_window_minutes": 60,
        "preview_timeout_seconds": 10.0,
        "preview_max_rows": 50_000_000,
        "warn_per_day": 150,
        "ack_per_day": 300,
        "block_per_day": 10_000,
        "warn_match_ratio": 0.10,
        "block_match_ratio": 0.50,
        "min_rows_for_ratio": 1000,
    }


@pytest.mark.parametrize(
    "override",
    [
        {"warn_per_day": 300},
        {"ack_per_day": 20_000},
        {"warn_match_ratio": 0.6},
        {"preview_window_minutes": 0},
    ],
)
def test_bands_out_of_order_fail_at_startup(override):
    with pytest.raises(ValidationError):
        DetectionGuardSettings(**override)


def test_every_threshold_takes_its_env_override(monkeypatch):
    for name, value in {
        "ENABLED": "false",
        "PREVIEW_WINDOW_MINUTES": "30",
        "PREVIEW_TIMEOUT_SECONDS": "2.5",
        "PREVIEW_MAX_ROWS": "1000",
        "WARN_PER_DAY": "10",
        "ACK_PER_DAY": "20",
        "BLOCK_PER_DAY": "30",
        "WARN_MATCH_RATIO": "0.2",
        "BLOCK_MATCH_RATIO": "0.3",
        "MIN_ROWS_FOR_RATIO": "5",
    }.items():
        monkeypatch.setenv(f"DFE_ENGINE_DETECTION_GUARD_{name}", value)
    monkeypatch.setenv("DFE_ENGINE_ENV", "dev")
    monkeypatch.setenv("DFE_ENGINE_AUTH_ENABLED", "false")

    guard = load_settings().hunts.detection_guard

    assert guard.model_dump() == {
        "enabled": False,
        "preview_window_minutes": 30,
        "preview_timeout_seconds": 2.5,
        "preview_max_rows": 1000,
        "warn_per_day": 10,
        "ack_per_day": 20,
        "block_per_day": 30,
        "warn_match_ratio": 0.2,
        "block_match_ratio": 0.3,
        "min_rows_for_ratio": 5,
    }
