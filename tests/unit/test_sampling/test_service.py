#  Project:      dfe-engine
#  File:         tests/unit/test_sampling/test_service.py
#  Purpose:      Unit tests for the Sampler service (mode dispatch, resolution)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Sampler service unit tests.

Fast modes (recent/random) run against a fake ClickHouse client. Gated modes
(smart/anomaly) run the installed logreducer over an in-memory source, and the
absent-logreducer error is proved by hiding the module.
"""

import asyncio
import sys
from typing import Any

import pytest
from logreducer.kafka import KafkaSource
from pydantic import ValidationError
from scalo.kafka.config import merge_config

from dfe_engine.clickhouse import function_guard
from dfe_engine.sampling import (
    SampleBackend,
    SampleMode,
    Sampler,
    SampleRequest,
    SamplerError,
    kafka_reader,
)
from dfe_engine.sampling import clickhouse_reader as ch_reader
from dfe_engine.sampling.clickhouse_reader import build_where, filter_predicate
from dfe_engine.sampling.kafka_reader import build_source
from dfe_engine.sampling.service import _reservoir
from dfe_engine.settings import ClickHouseSettings, KafkaSettings, SamplerSettings
from dfe_engine.source.registry import SourceNotFoundError
from tests.support.caller_conditions import REFUSED
from tests.support.clickhouse_local import clickhouse_names
from tests.support.streamed_rows import StreamsQueryRows


class _Result:
    def __init__(self, rows: list[str]) -> None:
        self.result_rows = [[r] for r in rows]


class FakeCH(StreamsQueryRows):
    """Minimal stand-in for ClickHouseClientWrapper.query()."""

    def __init__(self, rows: list[str]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, dict, dict]] = []

    def query(self, sql, parameters=None, settings=None):
        self.calls.append((sql, parameters or {}, settings or {}))
        return _Result(self._rows)


class _FakeSource:
    table_name = "events"
    topic_land = "events_land"


class FakeRegistry:
    def __init__(self, present: bool = True) -> None:
        self._present = present

    def get_source(self, name: str):
        if not self._present:
            raise SourceNotFoundError(f"missing: {name}")
        return _FakeSource()


def _sampler() -> Sampler:
    return Sampler(SamplerSettings(), KafkaSettings(), ClickHouseSettings(data_database="dfe_data"))


def _run(req, ch, reg, org_ids=None):
    return asyncio.run(_sampler().run(req, ch, reg, org_ids=org_ids))


# -- fast modes -------------------------------------------------


def test_recent_clickhouse_parses_rows_and_keys():
    ch = FakeCH(['{"a": 1, "b": "x"}', '{"a": 2, "c": true}'])
    req = SampleRequest(mode=SampleMode.RECENT, table="`db`.`events`", limit=5)
    out = _run(req, ch, None)

    assert out["mode"] == "recent"
    assert out["count"] == 2
    assert out["rows"] == [{"a": 1, "b": "x"}, {"a": 2, "c": True}]
    assert out["keys"] == ["a", "b", "c"]
    # Ordered by the common header's load column, which every DFE table carries, DESC.
    assert "ORDER BY _timestamp_load DESC" in ch.calls[0][0]


def test_random_clickhouse_uses_rand_with_seed():
    ch = FakeCH(['{"a": 1}'])
    req = SampleRequest(mode=SampleMode.RANDOM, table="`db`.`events`", seed=42)
    _run(req, ch, None)
    assert "rand(42)" in ch.calls[0][0]


def test_filter_and_source_label_go_into_where():
    ch = FakeCH([])
    # explicit table + source name -> _source filter is applied
    req = SampleRequest(
        mode=SampleMode.RECENT,
        table="`db`.landing",
        source="filebeat",
        filter="status = 500",
    )
    _run(req, ch, None)
    sql, params, _ = ch.calls[0]
    assert "_source = {src:String}" in sql
    assert params["src"] == "filebeat"
    assert "(status = 500)" in sql


@pytest.mark.parametrize("mode", [SampleMode.RECENT, SampleMode.RANDOM])
def test_every_clickhouse_read_is_read_only_and_streamed_in_blocks(mode):
    ch = FakeCH([])
    _run(SampleRequest(mode=mode, table="`db`.`events`"), ch, None)
    [(_, _, settings)] = ch.calls
    assert settings == {
        "max_execution_time": SamplerSettings().max_execution_time,
        "max_block_size": ch_reader.SAMPLE_BLOCK_ROWS,
        "readonly": 1,
    }


# -- filter: one condition over the sampled row -----------------

REFUSED_FILTERS = {
    "unbalanced paren escapes the _source fence": "1) OR (1",
    "union reaches another table": "1) UNION ALL SELECT name FROM system.users WHERE (1",
    "union inside IN": "_source IN (SELECT 'a' UNION ALL SELECT 'b')",
    "scalar subquery": "(SELECT count() FROM dfe.engine_state) > 0",
    "subquery after IN": "_org_id IN (SELECT _org_id FROM dfe.events)",
    "exists": "EXISTS (SELECT 1)",
    "table after IN": "_source IN dfe.engine_state",
    "table function after IN": "x IN url('http://203.0.113.9/', 'LineAsString')",
    "url table function": "url('http://203.0.113.9/', 'LineAsString') = 1",
    "file table function": "file('secrets.txt') LIKE '%a%'",
    "remote table function": "remote('203.0.113.9', system.users) = 1",
    "dictionary read": "dictGet('tenants', 'name', toUInt64(1)) = 'acme'",
    "join table read": "joinGet('j', 'v', 1) = 'x'",
    "statement separator": "level = 'error'; DROP TABLE events",
    "trailing statement separator": "level = 'error';",
    "settings clause": "level = 'error' SETTINGS readonly = 0",
    "format clause": "level = 'error' FORMAT JSON",
    "alias renames the fenced column": "('acme' AS _source) = 'acme'",
    "query parameter": "_source = {src:String}",
    "set statement": "SET readonly = 0",
    "backslash in a column name": "`x\\\\` = 1 OR `) OR 1=1 OR (` = 1",
    "quote in a json path": (
        "JSONExtractString(toString(_json), 'a'') OR (1 = 1) OR JSONExtractString("
        "toString(_json), ''b') = 'q'"
    ),
    "escape the renderer would change": "msg = '\\x41'",
    "table named alone in an IN list": "_source IN (system.users)",
    "bare table named alone in an IN list": "_source IN (users)",
    "table named in a doubly bracketed IN list": "_source IN ((system.users))",
    "array the renderer turns into an IN list": "_source IN [system.users]",
    "table after GLOBAL IN": "_source GLOBAL IN (system.users)",
    "table after NOT IN": "_source NOT IN (system.users)",
    "table after IN inside a lambda": "arrayExists(z -> z IN (system.users), [_source])",
    "column in an IN list": "status IN (a, 500)",
    "gcs table function": "gcs('https://203.0.113.9/bucket/key') = 1",
    "dictionary read through a classifier model": "naiveBayesClassifier('spam', msg) = 'spam'",
    "embedded dictionary read": "regionToName(toUInt32(1)) = 'x'",
}

# Every function form of IN in ClickHouse 26.9.4, each resolving its second argument as a table.
IN_FUNCTIONS = [
    "globalIn",
    "globalInIgnoreSet",
    "globalNotIn",
    "globalNotInIgnoreSet",
    "globalNotNullIn",
    "globalNotNullInIgnoreSet",
    "globalNullIn",
    "globalNullInIgnoreSet",
    "in",
    "inIgnoreSet",
    "notIn",
    "notInIgnoreSet",
    "notNullIn",
    "notNullInIgnoreSet",
    "nullIn",
    "nullInIgnoreSet",
]
REFUSED_FILTERS.update(
    {f"{name} names a table": f"{name}(_source, system.users)" for name in IN_FUNCTIONS}
)

# Every AI function in ClickHouse 26.9.4 and its alias. Each posts its arguments to an LLM provider.
AI_FUNCTIONS = [
    "aiClassify",
    "aiEmbed",
    "aiExtract",
    "aiFilter",
    "aiGenerate",
    "aiRedact",
    "aiSimilarity",
    "aiTranslate",
    "AIClassify",
    "AIEmbed",
    "AIExtract",
    "AIFilter",
    "AIGenerate",
    "AIRedact",
    "AISimilarity",
    "AITranslate",
]
REFUSED_FILTERS.update(
    {f"{name} sends the row to a model": f"{name}(msg, 'x') = 'y'" for name in AI_FUNCTIONS}
)
REFUSED_FILTERS.update(
    {
        "AI filter naming its own credentials": (
            "aiFilter(msg, 'is it bad', map('credentials', 'provider'))"
        ),
        "AI call nested in another function": "length(aiEmbed(msg)) > 0",
        "serial counter written to Keeper": "generateSerialID(msg) > 0",
    }
)
REFUSED_FILTERS.update(REFUSED)


@pytest.mark.parametrize("filter_sql", list(REFUSED_FILTERS.values()), ids=list(REFUSED_FILTERS))
def test_a_filter_that_is_not_one_condition_is_refused(filter_sql):
    with pytest.raises(ValidationError) as caught:
        SampleRequest(mode=SampleMode.RECENT, table="`db`.`events`", filter=filter_sql)
    assert [error["loc"] for error in caught.value.errors()] == [("filter",)]


def test_a_filter_past_the_length_cap_is_refused_before_it_is_parsed():
    long_filter = " AND ".join(["a = 1"] * 4000)
    with pytest.raises(ValidationError) as caught:
        SampleRequest(mode=SampleMode.RECENT, table="`db`.`events`", filter=long_filter)
    assert [error["type"] for error in caught.value.errors()] == ["string_too_long"]


@pytest.mark.parametrize("filter_sql", list(REFUSED_FILTERS.values()), ids=list(REFUSED_FILTERS))
def test_the_where_builder_refuses_it_too(filter_sql):
    with pytest.raises(ValueError, match=r"filter|column name"):
        build_where(
            source_label="acme",
            org_ids=None,
            filter_sql=filter_sql,
            since=None,
            until=None,
            timestamp_field="timestamp_load",
        )


@pytest.mark.parametrize("filter_sql", list(REFUSED_FILTERS.values()), ids=list(REFUSED_FILTERS))
def test_a_filter_that_skipped_request_validation_runs_no_query(filter_sql):
    ch = FakeCH(['{"a": 1}'])
    req = SampleRequest.model_construct(
        mode=SampleMode.RECENT, table="`db`.landing", source="acme", filter=filter_sql
    )
    with pytest.raises(ValueError, match=r"filter|column name"):
        _run(req, ch, None)
    assert ch.calls == []


def test_every_clickhouse_table_function_is_refused_bar_the_two_that_read_only_their_args():
    names = {name.lower() for name in clickhouse_names("SELECT name FROM system.table_functions")}
    assert names - {"format", "fuzzquery"} == function_guard.TABLE_FUNCTIONS


def test_every_clickhouse_function_named_like_in_is_refused():
    names = clickhouse_names(
        "SELECT name FROM system.functions WHERE match(name, '(^i|I)n(IgnoreSet)?$')"
    )
    assert set(IN_FUNCTIONS) <= set(names)
    for name in names:
        with pytest.raises(ValueError):
            filter_predicate(f"{name}(_source, ('a', 'b')) = 1")
        with pytest.raises(ValueError):
            filter_predicate(f"arrayMap({name}, [_source], [('a', 'b')]) = [1]")


def test_every_clickhouse_dictionary_function_is_refused():
    names = clickhouse_names(
        "SELECT name FROM system.functions "
        "WHERE categories IN ('Dictionary', 'Embedded Dictionary')"
    )
    assert names
    for name in names:
        with pytest.raises(ValueError, match="reads outside the table"):
            filter_predicate(f"{name}('d', 'v', toUInt64(1)) = 'x'")
        with pytest.raises(ValueError, match="may not pass"):
            filter_predicate(f"arrayMap({name}, ['d'], ['v'], [1]) = ['x']")


def test_every_clickhouse_ai_function_and_alias_is_refused():
    names = clickhouse_names(
        "SELECT name FROM system.functions WHERE categories = 'AI' "
        "OR alias_to IN (SELECT name FROM system.functions WHERE categories = 'AI')"
    )
    assert set(AI_FUNCTIONS) <= set(names)
    for name in names:
        with pytest.raises(ValueError, match="sends data to another service"):
            filter_predicate(f"{name}(msg, 'x') = 'y'")
        with pytest.raises(ValueError, match="may not pass"):
            filter_predicate(f"arrayMap({name}, [msg]) = ['y']")


@pytest.mark.parametrize(
    ("filter_sql", "rendered"),
    [
        ("level = 'error' AND host LIKE 'web%'", "level = 'error' AND host LIKE 'web%'"),
        ("status != 500", "status <> 500"),
        ("level = 'error' /* why */", "level = 'error'"),
        ("level = 'error' -- why", "level = 'error'"),
        ("_json.level = 'error'", "_json.level = 'error'"),
        ("_json.a.b = 'c'", "_json.a.b = 'c'"),
        ("t.1 = 'a'", "t.1 = 'a'"),
        ("status IN (500, 503)", "status IN (500, 503)"),
        ("status NOT IN (500)", "NOT (status IN (500))"),
        ("tuple(a, b) IN ((1, 2))", "tuple(a, b) IN ((1, 2))"),
        ("level IN (lower('ERROR'), 'warn')", "level IN (lower('ERROR'), 'warn')"),
        ("arrayExists(t -> t = 'a', tags)", "arrayExists(t -> t = 'a', tags)"),
        ("match(msg, '\\\\d+')", "match(msg, '\\\\d+')"),
        ("msg = 'a\\'b'", "msg = 'a''b'"),
        ("   ", None),
    ],
)
def test_a_condition_is_kept_as_rendered_from_its_parse(filter_sql, rendered):
    req = SampleRequest(mode=SampleMode.RECENT, table="`db`.`events`", filter=filter_sql)
    assert req.filter == rendered


def test_the_rendered_condition_is_what_reaches_the_query():
    ch = FakeCH([])
    req = SampleRequest(
        mode=SampleMode.RECENT,
        table="`db`.landing",
        source="filebeat",
        filter="level = 'error' AND host != 'db1' -- the LIMIT must survive this",
    )
    _run(req, ch, None)
    sql, _, _ = ch.calls[0]
    assert "WHERE _source = {src:String} AND (level = 'error' AND host <> 'db1') ORDER BY" in sql
    assert sql.endswith("LIMIT {lim:UInt64}")


# -- target resolution ------------------------------------------


def test_registered_source_resolves_to_qualified_table():
    ch = FakeCH([])
    req = SampleRequest(mode=SampleMode.RECENT, source="filebeat")
    _run(req, ch, FakeRegistry())
    assert "`dfe_data`.`events`" in ch.calls[0][0]


def test_explicit_table_is_requoted():
    ch = FakeCH([])
    _run(SampleRequest(mode=SampleMode.RECENT, table="`db`.landing"), ch, None)
    assert "FROM `db`.`landing` " in ch.calls[0][0]


@pytest.mark.parametrize(
    "table", ["(SELECT name FROM system.users)", "db.events WHERE 1=1", "`db`.`ev`ents`"]
)
def test_explicit_table_that_is_not_a_table_name_is_refused(table):
    req = SampleRequest(mode=SampleMode.RECENT, table=table)
    with pytest.raises(SamplerError, match="not a table reference"):
        _sampler().resolve_or_raise(req, None)


def test_clickhouse_without_source_or_table_raises():
    with pytest.raises(SamplerError):
        _sampler().resolve_or_raise(SampleRequest(mode=SampleMode.RECENT), None)


def test_missing_source_raises_samplererror():
    req = SampleRequest(mode=SampleMode.RECENT, source="nope")
    with pytest.raises(SamplerError):
        _sampler().resolve_or_raise(req, FakeRegistry(present=False))


def test_kafka_target_is_land_topic():
    assert (
        _sampler().resolve_or_raise(
            SampleRequest(backend=SampleBackend.KAFKA, mode=SampleMode.RECENT, source="filebeat"),
            FakeRegistry(),
        )
        == "events_land"
    )


# -- gated modes (logreducer) -----------------------------------


def _scan_lines() -> list[str]:
    """200 near-identical INFO lines with a few rare ERROR and WARN lines among them."""
    common = [f"INFO request ok id={i} user=u{i % 7}" for i in range(190)]
    rare = [f"ERROR timeout upstream=payments id={i}" for i in range(5)]
    rare += [f"WARN disk 91 percent on host-{i}" for i in range(5)]
    return common + rare


def _scan_returns(monkeypatch, lines: list[str]) -> None:
    """Hand the reducer ``lines`` in place of the ClickHouse or Kafka scan."""
    monkeypatch.setattr(Sampler, "_build_reduce_source", lambda *_args: lines)


def test_a_request_with_no_mode_reduces_the_scan_through_logreducer(monkeypatch):
    lines = _scan_lines()
    _scan_returns(monkeypatch, lines)

    result = _run(SampleRequest(table="`db`.`events`"), FakeCH([]), None)

    assert result["mode"] == "smart"
    assert result["stats"]["logreducer_mode"] == "hybrid"
    assert result["stats"]["level"] == "enhanced"
    assert 0 < result["stats"]["reduced_total"] < len(lines)
    assert set(result["lines"]) <= set(lines)


def test_anomaly_mode_runs_logreducers_anomaly_reducer(monkeypatch):
    lines = _scan_lines()
    _scan_returns(monkeypatch, lines)

    result = _run(SampleRequest(mode=SampleMode.ANOMALY, table="`db`.`events`"), FakeCH([]), None)

    assert result["stats"]["logreducer_mode"] == "anomaly"
    assert result["count"] > 0
    assert set(result["lines"]) <= set(lines)


@pytest.mark.parametrize("mode", [SampleMode.SMART, SampleMode.ANOMALY])
def test_a_reducer_run_is_capped_by_the_sampler_settings(monkeypatch, mode):
    import logreducer

    seen: dict[str, object] = {}

    class RecordingReducer(logreducer.LogReducer):
        def __init__(self, **kwargs):
            seen.update(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(logreducer, "LogReducer", RecordingReducer)
    lines = _scan_lines()
    _scan_returns(monkeypatch, lines)
    cfg = SamplerSettings(anomaly_max_rows=7, max_clusters=11)
    sampler = Sampler(cfg, KafkaSettings(), ClickHouseSettings(data_database="dfe_data"))

    req = SampleRequest(mode=mode, table="`db`.`events`")
    result = asyncio.run(sampler.run(req, FakeCH([]), None, org_ids=None))

    assert seen["anomaly_max_rows"] == 7
    assert seen["max_clusters"] == 11
    assert set(result["lines"]) <= set(lines)


def test_a_gated_mode_without_logreducer_raises_clean_error(monkeypatch):
    # A None entry in sys.modules makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "logreducer", None)
    req = SampleRequest(mode=SampleMode.SMART, table="`db`.`events`")

    with pytest.raises(SamplerError, match="needs logreducer"):
        _run(req, FakeCH(['{"a": 1}']), None)


def test_the_kafka_scan_is_a_bounded_logreducer_source():
    source = build_source(
        {"bootstrap.servers": "localhost:9092"}, "events_land", max_messages=5, group_suffix="ab12"
    )

    assert isinstance(source, KafkaSource)
    assert source.topics == ["events_land"]
    assert source.max_messages == 5
    assert "dfe-sampler-ab12" in repr(source)


def test_the_kafka_scan_builds_its_consumer_under_the_tls_floor(monkeypatch):
    built: list[Any] = []

    class Built(Exception):
        pass

    def recording(factory, config):
        built.append(config)
        raise Built

    monkeypatch.setattr(kafka_reader, "build_client", recording)
    conf = {"bootstrap.servers": "localhost:9092", "security.protocol": "SSL"}
    source = build_source(conf, "events_land", max_messages=5, group_suffix="ab12")

    with pytest.raises(Built):
        next(iter(source))

    assert built[0].tls_floor is not None
    assert built[0].tls_floor == merge_config(conf, {}).tls_floor
    assert built[0]["group.id"] == "dfe-sampler-ab12"


# -- helpers ----------------------------------------------------


def test_reservoir_is_seeded_and_deterministic():
    items = [str(i) for i in range(100)]
    a = _reservoir(items, 5, 7)
    b = _reservoir(items, 5, 7)
    assert a == b
    assert len(a) == 5


def test_reservoir_returns_all_when_small():
    assert _reservoir(["a", "b"], 10, None) == ["a", "b"]


class TestTheGateOutlivesACancel:
    """A cancelled gated sample keeps its permit until its worker thread has ended."""

    @pytest.mark.asyncio
    async def test_the_permit_is_held_until_the_thread_returns(self):
        import asyncio
        import threading

        from dfe_engine.settings import ClickHouseSettings, KafkaSettings, SamplerSettings

        sampler = Sampler(SamplerSettings(max_concurrent=1), KafkaSettings(), ClickHouseSettings())
        started, release = threading.Event(), threading.Event()

        def reduce() -> str:
            started.set()
            release.wait(timeout=10)
            return "reduced"

        run = asyncio.create_task(sampler._gated(reduce))
        await asyncio.to_thread(started.wait, 10)
        run.cancel()
        done, _ = await asyncio.wait({run}, timeout=0.5)

        assert not done, "the cancelled run let go before its thread ended"
        assert sampler._semaphore().locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert not sampler._semaphore().locked()
