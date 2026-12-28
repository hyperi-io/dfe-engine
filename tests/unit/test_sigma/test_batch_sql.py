#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_batch_sql.py
#  Purpose:      Many rules in one query find what each finds by itself
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Batches of made-up rules against the plain form of each, on a real ClickHouse."""

import itertools
import json
import re
import subprocess
from random import Random

import pytest

from dfe_engine.clickhouse.quoting import quote_literal
from dfe_engine.sigma.batch_sql import write_batches
from dfe_engine.sigma.nodes import ANY, ONE, AllOf, AnyOf, Not, Number, Place, Regex, SameAs, Text
from dfe_engine.sigma.pattern_cache import quote_meta, slot
from dfe_engine.sigma.plain_sql import Column, write_condition
from tests.support.clickhouse_local import clickhouse_local

FIELDS = ("a", "b", "c", "d")
PLACES: tuple[Place, ...] = ("whole", "start", "end", "anywhere")
TYPES = dict.fromkeys(FIELDS, "Nullable(String)") | {"d": "Array(String)"}
COLUMNS: dict[str | None, Column] = {name: Column(name, many=name == "d") for name in FIELDS}
WORDS = [
    *("a", "s", "k", "ask", "x.exe", "\\ask.exe", "\\S", "$", "\\", "é", "É-", "7", "443"),
    *("\n", "a\n", "%_", "' ", "sk\\", "ß", "\u01c5", "kapal\u0131", "\u00f6i", "\u03c2", "?" * 3),
    *("x{60}y", "x{ 60 }y"),
]
FILL = [
    "",
    "",
    "",
    "\n",
    "\u0130",
    "\n\n",
    "x" * 20,
    "\\",
    "\u017f",
    "\u212a",
    "\U0001f600",
    "/dir\\",
    "a",
]
REGEXES = [
    r"s\w+\.exe$",
    r"^\S+$",
    r"k{2,}|\d$",
    r"(?i)ASK",
    r"[a-k]$",
    r"a.{0,40}\\",
    r"\bask\b",
    r"(?i)[-/]a",
    r"x(^a|s)",
    r"[\s-_]x",
    "(?i)\u00f6",
    r"[^]a]s",
    r"x\{60\}y",
    "(x{60}y|k)$",
]


def _test(random: Random):
    name, word = random.choice(FIELDS), random.choice(WORDS)
    roll = random.random()
    if roll < 0.1:
        return Regex(name, f"(?-s){random.choice(REGEXES)}")
    if roll < 0.15:
        return Number(name, "=", random.choice([7, 443]))
    if roll < 0.2:
        place = random.choice(PLACES)
        return SameAs(name, random.choice(FIELDS), place, cased=random.random() < 0.2)
    ends = [(word,), (ANY, word), (word, ANY), (ANY, word, ANY), (ANY, word, ONE), (word, ANY, "e")]
    return Text(name, random.choice(ends), cased=random.random() < 0.2)


def _tree(random: Random, depth: int = 3):
    roll = random.random()
    if not depth or roll < 0.35:
        return _test(random)
    if roll < 0.45:
        return Not(_tree(random, depth - 1))
    children = tuple(_tree(random, depth - 1) for _ in range(random.randint(2, 4)))
    return AllOf(children) if roll < 0.75 else AnyOf(children)


def _event(random: Random) -> str:
    many = [_value(random).replace("NULL", "''") for _ in range(random.randint(0, 2))]
    return f"{', '.join(_value(random) for _ in FIELDS[:3])}, [{', '.join(many)}]"


def _value(random: Random) -> str:
    text = "".join(
        random.choice(FILL) + random.choice((str, str.upper, str.lower))(random.choice(WORDS))
        for _ in range(random.randint(0, 3))
    )
    return "NULL" if random.random() < 0.1 else quote_literal(text + random.choice(FILL))


def _run(query: str) -> list[list]:
    done = subprocess.run(
        [*clickhouse_local(), "--multiquery", "--output-format=JSONCompactEachRow"],
        input=query,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert done.returncode == 0, done.stderr[:2000]
    return [json.loads(line) for line in done.stdout.splitlines()]


def _differences(batches: list[dict], events: list[str]) -> list[list]:
    """Return each rule and event the batches and the plain form disagree on, then totals."""
    rules = {key: rule for batch in batches for key, rule in batch.items()}
    queries = []
    for batch in batches:
        done = write_batches(batch, COLUMNS, events="events", keep=("id",), most_bytes=2**18)
        assert (done.refused, len(done.queries) <= 2) == ({}, True)
        queries += done.queries
    assert sorted(key for batch in queries for key in batch.rules) == sorted(rules)
    declared = ", ".join(f"{name} {ch_type}" for name, ch_type in TYPES.items())
    statements = [
        f"CREATE TABLE events (id UInt32, {declared}) ENGINE = Memory",
        f"INSERT INTO events VALUES {', '.join(events)}",
        "CREATE TABLE hits (key String, id UInt32, plain Bool) ENGINE = Memory",
    ]
    statements += [
        f"INSERT INTO hits SELECT {list(batch.rules)}[rule], id, 0 FROM ({batch.sql})"
        for batch in queries
    ]
    statements += [
        f"INSERT INTO hits SELECT {quote_literal(key)}, id, 1 FROM events"
        f" WHERE {write_condition(rule, COLUMNS)}"
        for key, rule in rules.items()
    ]
    statements.append(
        "SELECT key, id, countIf(plain), countIf(NOT plain) FROM hits"
        " GROUP BY key, id HAVING countIf(plain) != countIf(NOT plain) ORDER BY key, id LIMIT 20"
    )
    statements.append("SELECT uniqExact(key), count() FROM hits WHERE plain")
    return _run(";\n".join(statements))


@pytest.mark.parametrize(("depth", "size"), [(3, 300), (1, 3)])
def test_a_batch_finds_what_each_rule_finds_by_itself(depth, size):
    """Vectorscan runs a small set of short patterns on other code than a large one."""
    random = Random(11)
    batches = [
        {f"r{first + n}": _tree(random, depth) for n in range(size)}
        for first in range(0, 300, size)
    ]
    events = [f"({n}, {_event(random)})" for n in range(3000)]
    *wrong, [fired, hits] = _differences(batches, events)
    rules = {key: rule for batch in batches for key, rule in batch.items()}
    assert [(rules[key], events[n], plain, batch) for key, n, plain, batch in wrong] == []
    assert fired > 200
    assert hits > 100_000


def test_rules_too_many_for_one_query_split_on_whether_they_name_a_program():
    named = {
        f"named{n}": AllOf((Text("a", (ANY, f"\\p{n}.exe")), Text("b", (ANY, "x", ANY))))
        for n in range(3)
    }
    loose = {f"loose{n}": Text("b", (ANY, f"{n}" * 90, ANY)) for n in range(3)}
    rules = loose | named
    [whole] = write_batches(
        rules, COLUMNS, events="events", keep=("id",), most_bytes=48 * 1024
    ).queries
    assert whole.rules == tuple(rules)
    split = write_batches(
        rules, COLUMNS, events="events", keep=("id",), most_bytes=len(whole.sql) - 1
    )
    where = {batch.rules: re.findall(r"events WHERE (.*?)\)", batch.sql) for batch in split.queries}
    assert set(where) == {tuple(named), tuple(loose)}
    assert where[tuple(loose)] == []
    assert where[tuple(named)] != []


_MISSES = (
    "SELECT sumIf(value, event = 'RegexpWithMultipleNeedlesGlobalCacheMiss') FROM system.events"
)


def _compiled(query: str) -> int:
    """Return how many pattern sets the server compiled while it ran *query* a block at a time."""
    # The hash reads every column, so none of the query's scans is pruned away.
    *_, [misses] = _run(
        f"SELECT sum(cityHash64(*)) FROM ({query})"
        f" SETTINGS max_block_size = 100, max_threads = 1;\n{_MISSES}"
    )
    return int(misses)


def _skip_an_older_hash() -> None:
    """Skip where the server hashes a pattern set in another way than the writer works out."""
    [[version]] = _run("SELECT version()")
    if tuple(map(int, version.split(".")[:2])) < (26, 3):
        pytest.skip(f"ClickHouse {version} hashes a pattern set with an older boost")


_PATTERN_SETS = {
    "every_tail_length": [("abcdefgh" * 3)[:n] for n in range(1, 25)],
    "one_long_pattern": [r"(?-s)^c:\\windows\\system32\\[a-z]{1,40}\.exe$"],
    "folded_and_written": [r"(?i)^c:\\users\\", r"(?i)powershell[\s\S]*-enc", r"(?-s)abc$"],
    "outside_ascii": ["kapal\u0131\\.exe", "\u00e9-\u00df-\U0001f600", "\u01c5\u03c2"],
    "quoted": [quote_meta("c:\\temp\\a+b(1).exe"), quote_meta("-enc {x}[0]:?*|^$.")],
    "salted": ["(?:)(?:)(?i)mimikatz", "(?:)^cmd"],
}


def test_the_server_caches_a_pattern_set_in_the_slot_worked_out_for_it():
    """A second set predicted to share a set's slot pushes it out, so it is compiled thrice."""
    _skip_an_older_hash()
    statements = []
    for n, patterns in enumerate(_PATTERN_SETS.values()):
        wanted = slot(patterns)
        other = next(text for k in itertools.count() if slot([text := f"p{n}_{k}"]) == wanted)
        for found in (patterns, [other], patterns):
            statements.append(
                "SELECT multiMatchAllIndices(toString(number),"
                f" [{', '.join(map(quote_literal, found))}]) FROM numbers(1)"
            )
        statements.append(_MISSES)
    totals = [int(total) for [total] in _run(";\n".join(statements))[3::4]]
    compiled = [after - before for before, after in itertools.pairwise([0, *totals])]
    assert dict(zip(_PATTERN_SETS, compiled, strict=True)) == dict.fromkeys(_PATTERN_SETS, 3)


def test_regexp_quote_meta_quotes_as_the_server_does():
    text = "".join(map(chr, range(1, 128))) + "é\u01c5"
    [[quoted]] = _run(f"SELECT regexpQuoteMeta({quote_literal(text)})")
    assert quote_meta(text) == quoted


def test_two_scans_of_a_query_never_share_a_cache_slot():
    """Two that do are compiled again on every block, which took one 558 rule query 15 times longer."""
    _skip_an_older_hash()
    wanted = slot(["yyy"])
    clashing = next(text for n in range(10_000) if slot([text := f"zz{n}"]) == wanted)
    events = (
        "(SELECT toString(number) AS a, toString(number) AS b, number AS id FROM numbers(10000))"
    )
    unsalted = (
        f"SELECT multiMatchAllIndices(a, ['{clashing}']), multiMatchAllIndices(b, ['yyy'])"
        f" FROM {events}"
    )
    assert _compiled(unsalted) > 100
    rules = {"a": Text("a", (ANY, clashing, ANY)), "b": Text("b", (ANY, "yyy", ANY))}
    [batch] = write_batches(rules, COLUMNS, events=events, keep=("id",), most_bytes=2**16).queries
    assert _compiled(batch.sql) == 2


@pytest.mark.parametrize(
    ("rule", "value", "salted"),
    [
        (lambda n: Regex("a", f"(?-s)^x{n}$"), "x{n}", "['(?:)(?-s)^"),
        (lambda n: Text("a", (ANY, f"q{n}", ONE, ANY)), "q{n}z", "['(?:)(?i)"),
    ],
    ids=["an_anchored_regex", "a_folded_text"],
)
def test_a_salted_late_scan_finds_what_it_found(rule, value, salted):
    _skip_an_older_hash()
    events = "(SELECT toString(number) AS a, number AS id FROM numbers(10000))"

    def written(n: int):
        rules = {"r": rule(n)}
        [batch] = write_batches(
            rules, COLUMNS, events=events, keep=("id",), most_bytes=2**16
        ).queries
        return rules, batch, n

    rules, batch, n = next(found for found in map(written, range(20_000)) if salted in found[1].sql)
    word = value.format(n=n)
    values = [word, word.upper(), f"{word}\n", f"a{word}", f"{word}a", "none", ""]
    rows = [f"({at}, {quote_literal(found)}, '', '', [])" for at, found in enumerate(values)]
    *wrong, [fired, hits] = _differences([rules], rows)
    assert (wrong, fired) == ([], 1)
    assert hits >= 1
    assert _compiled(batch.sql) == batch.sql.count("multiMatchAllIndices(")


@pytest.mark.parametrize("parts", [(ANY, "abc", ANY), (ANY, "q", ONE, ANY)], ids=["plain", "late"])
def test_scans_of_the_same_patterns_share_a_cache_slot(parts):
    events = (
        "(SELECT toString(number) AS a, toString(number) AS b, number AS id FROM numbers(10000))"
    )
    rules = {name: Text(name, parts) for name in ("a", "b")}
    [batch] = write_batches(rules, COLUMNS, events=events, keep=("id",), most_bytes=2**16).queries
    assert batch.sql.count("multiMatchAllIndices(") == 2
    assert "(?:)" not in batch.sql
    assert _compiled(batch.sql) == 1


def test_a_query_with_more_scans_than_cache_slots_is_still_written():
    names = [f"f{n}" for n in range(600)]
    rules = {name: Text(name, (ANY, f"text of {name}", ANY)) for name in names}
    columns: dict[str | None, Column] = {name: Column(name) for name in names}
    [batch] = write_batches(rules, columns, events="events", keep=("id",), most_bytes=2**22).queries
    assert batch.rules == tuple(rules)
    assert batch.sql.count("multiMatchAllIndices(") == 600
    assert max(map(len, re.findall(r"(?:\(\?:\))+", batch.sql))) <= 63 * len("(?:)")


@pytest.mark.parametrize(
    "parts",
    [("x", *[ONE] * 100, "y"), (ANY, "x" * 5000, ANY), (ANY, "")],
    ids=["many_wildcards", "a_long_text", "an_empty_ending"],
)
def test_a_text_no_scan_can_hold_still_runs(parts):
    fitting = "".join("z" if part in (ANY, ONE) else part for part in parts)
    events = [f"(0, {quote_literal(fitting)}, '', '', [])", "(1, 'other', '', '', [])"]
    *wrong, [fired, _] = _differences([{"rule": Text("a", parts)}], events)
    assert (wrong, fired) == ([], 1)


def test_the_events_test_holds_whichever_field_names_the_program():
    """The two fields' names are joined with OR, and the test covers both."""
    rules = {"a": Text("a", ("x",)), "b": Text("b", ("x",))}
    [batch] = write_batches(
        rules, COLUMNS, events="events", keep=("id",), most_bytes=48 * 1024, where="id < 2"
    ).queries
    declared = ", ".join(f"{name} {ch_type}" for name, ch_type in TYPES.items())
    rows = ", ".join(
        f"({n}, {values}, '', [])" for n, values in enumerate(("'x', ''", "'', 'x'") * 2)
    )

    found = _run(
        f"CREATE TABLE events (id UInt32, {declared}) ENGINE = Memory;"
        f"INSERT INTO events VALUES {rows};"
        f"SELECT rule, id FROM ({batch.sql}) ORDER BY id"
    )

    assert " OR " in batch.sql[: batch.sql.index("events WHERE") + 200]
    assert found == [[1, 0], [2, 1]]


def test_a_kept_column_may_not_take_a_name_the_query_uses():
    with pytest.raises(ValueError, match="hits"):
        write_batches({}, COLUMNS, events="events", keep=("hits",), most_bytes=1024)


@pytest.mark.parametrize(
    ("rules", "early", "late"),
    [
        (
            {
                "inside": Text("a", (ANY, "one", ANY)),
                "ends": Text("a", (ANY, "three")),
                "starts": Text("a", ("four", ANY)),
            },
            1,
            0,
        ),
        ({"dash": Text("a", (ANY, "a\u2013b", ANY)), "one": Text("a", (ANY, "one", ANY))}, 2, 0),
        ({"regex": Regex("a", r"three\s+four")}, 1, 1),
        ({"regex_and_more": AllOf((Regex("a", "[ab]c"), Text("b", ("two",))))}, 0, 1),
        ({"always": Regex("a", "[ab][cd]"), "one": Text("a", (ANY, "one", ANY))}, 1, 1),
        ({"always": Regex("a", "[ab][cd]"), "regex": Regex("a", r"three\s+four")}, 1, 2),
        ({"short": Text("a", (ANY, "-c", ANY))}, 0, 1),
        ({"cased": Text("a", (ANY, "Two", ANY), cased=True)}, 1, 1),
    ],
    ids=["plain", "dash", "regex", "regex_and_more", "always", "always_apart", "short", "cased"],
)
def test_only_plain_text_is_scanned_for_in_every_event(rules, early, late):
    """One slow pattern in a scan costs more than the scan does without it."""
    [batch] = write_batches(
        rules, COLUMNS, events="events", keep=("id",), most_bytes=48 * 1024
    ).queries
    scans = re.findall(r"multiMatchAllIndices\((\w+)", batch.sql)
    assert (scans.count("lower"), scans.count("ifNull")) == (early, late)


@pytest.mark.parametrize(
    "test",
    [Text(None, (ANY, "x", ANY)), Text("gone", ("x",)), SameAs("a", "gone", "start")],
    ids=["a_keyword", "no_column", "no_other_column"],
)
def test_a_rule_on_a_field_no_column_holds_leaves_the_batch(test):
    rules = {"bad": AllOf((Text("b", ("y",)), test)), "good": Text("a", ("x",))}
    done = write_batches(rules, COLUMNS, events="events", keep=("id",), most_bytes=48 * 1024)
    assert list(done.refused) == ["bad"]
    assert [batch.rules for batch in done.queries] == [("good",)]


@pytest.mark.parametrize("pattern", ["(", "a{2000}"])
def test_a_regex_clickhouse_would_reject_leaves_the_batch(pattern):
    rules = {"bad": Regex("a", pattern), "good": Text("a", ("x",))}
    done = write_batches(rules, COLUMNS, events="events", keep=("id",), most_bytes=48 * 1024)
    assert set(done.refused) == {"bad"}
    assert [batch.rules for batch in done.queries] == [("good",)]
