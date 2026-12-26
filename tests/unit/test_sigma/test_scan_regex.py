#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_scan_regex.py
#  Purpose:      The scan pattern of a regular expression never misses what match() finds
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rewritten patterns and the originals, run on a real ClickHouse over awkward text."""

import json
import subprocess
from random import Random

import pytest
import re2

from dfe_engine.clickhouse.quoting import quote_literal
from dfe_engine.sigma.scan_regex import scan_pattern
from tests.support.clickhouse_local import clickhouse_local
from tests.support.present import present

PIECES = [
    *("a", "b", "k", "s", ".", r"\.", r"\\", " ", "-", "é", "]"),
    *(r"\d", r"\D", r"\w", r"\W", r"\s", r"\S", r"\b", r"\t"),
    *("[ab]", "[^a]", r"[^\s]", r"[\w.-]", "[a-k]", r"[^\\/]"),
    *("[-/]", r"[\s-_]", r"[^\s-x]", r"[^\S]", r"[\Sb]", r"[^\W]", "[]a]", "[a-]", "^"),
]
REPEATS = ["", "", "", "", "*", "+", "?", "{2}", "{1,3}", "{2,}", "{1,64}", "{60,}", "+?"]
TEXT = [
    *("a", "b", "k", "s", "A", "K", "S", ".", "\\", "/", " ", "-", "]", "7", "é", "É"),
    *("\t", "\n", "\r", "\x0b", "\x0c", "\0", "\u00a0", "\u212a", "\u017f", "\U0001f600", "\u2013"),
]
WRITTEN = [
    r"a\Sb",
    r"^\S+$",
    r"(^a{4}$)|(^b{8}$)",
    r"\bkeys\b",
    r"^x[{1,20}]$",
    r"(?:\.|\b){4}",
    r"a.{0,5}(?:/c|/r).+b]::\(",
    r"(k[l˪]m|s)(\\|\"|\s|$)",
    r"\\[^\\]{1,256}$",
    "^x[{1,60}]$",
    "x[{ 60 }]",
    "a^b|k",
    "k(^a|b)",
    r"(a|^b)k",
    r"[^]ab]k",
    r"[]ab]k",
    "x{060}y",
    r"x\{60\}y",
]


def _pattern(random: Random) -> str:
    parts = [random.choice(PIECES) + random.choice(REPEATS) for _ in range(random.randint(1, 5))]
    if random.random() < 0.3:
        at = random.randrange(len(parts))
        parts[at] = f"({parts[at]}|{random.choice(PIECES)}){random.choice(REPEATS)}"
    body = "".join(parts)
    head = random.choice(["(?-s)", "(?i-s)", "(?s)"])
    return head + random.choice(["", "", "^"]) + body + random.choice(["", "", "$"])


def _valid(pattern: str) -> bool:
    try:
        re2.compile(pattern)
    except re2.error:
        return False
    return True


def test_the_scan_finds_all_that_match_does_and_an_exact_one_nothing_more():
    random = Random(7)
    made = [f"(?-s){p}" for p in WRITTEN] + [_pattern(random) for _ in range(600)]
    scans = {p: scan for p in made if _valid(p) and (scan := scan_pattern(p))}
    texts = ["".join(random.choices(TEXT, k=random.randint(1, 80))) for _ in range(400)]
    texts += [f"a{odd}b" for odd in TEXT] + ["aaaa", "b" * 8, "x{", "x" * 70, "keys", "km "]
    texts += ["x{060}y", "x{60}y", "]k"]
    raw = "".join(f"\\x{byte:02x}" for byte in b"a\xffb \xc3 keys")
    wrong = [
        f"[arrayExists(x -> {found} > {scanned}, arrayPushBack(t, '{raw}')),"
        f" arrayExists(x -> {found} < {scanned}, t)]"
        for p, scan in scans.items()
        for found in [f"match(x, {quote_literal(p)})"]
        for scanned in [
            f"has(multiMatchAllIndices(x, [{quote_literal(scan.pattern)}, 'never']), 1)"
        ]
    ]
    held = f"SELECT materialize([{', '.join(map(quote_literal, texts))}]) AS t"
    query = f"SELECT [{', '.join(wrong)}] FROM ({held})"
    done = subprocess.run(
        [*clickhouse_local(), "--format=JSONCompactEachRow"],
        input=query,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert done.returncode == 0, done.stderr[:2000]
    answers = list(zip(scans, json.loads(done.stdout)[0], strict=True))
    assert [p for p, (missed, _) in answers if missed] == []
    assert [p for p, (_, extra) in answers if extra and scans[p].exact] == []
    assert len(scans) > 300
    assert sum(scan.exact for scan in scans.values()) > 40


@pytest.mark.parametrize(
    "pattern",
    [
        ".*",
        "a?",
        r"\b",
        "(?m)^a$",
        r"\pL",
        "[[:alpha:]]",
        "(?i:a)",
        "a{50}" * 11,
        r"\x41",
        "a\0b",
        "(^a)+",
        "(?i)\u00f6l",
        "[^]foo[ab]x",
        "ab{00,3}c",
        "a{0" + "1" * 4301 + "}",
    ],
)
def test_a_pattern_the_scan_cant_be_trusted_with_has_none(pattern):
    assert scan_pattern(pattern) is None


@pytest.mark.parametrize(
    ("pattern", "holds"),
    [
        (r"(?i)Net\s+Config", "config"),
        ("abc?d", "ab"),
        ("ab{0,3}cdef", "cdef"),
        ("ab{2}cd", "ab"),
        (r"(abc|x)yz\.exe$", "yz.exe"),
        ("x(ab)*longer", "longer"),
        (r"a\\bc", r"a\bc"),
        ("a\u00c9bc", "bc"),
        ("abc|def", ""),
        (r"\w+[ab]", ""),
    ],
)
def test_the_text_every_match_holds(pattern, holds):
    assert present(scan_pattern(pattern)).holds == holds


def test_a_match_always_holds_the_text():
    random = Random(23)
    made = filter(_valid, (_pattern(random) for _ in range(600)))
    scans = {p: scan for p in made if (scan := scan_pattern(p))}
    texts = ["".join(random.choices(TEXT, k=random.randint(1, 30))) for _ in range(2000)]
    folded = str.maketrans({"\u017f": "s", "\u212a": "k"})
    held = 0
    for pattern, scan in scans.items():
        found = [text for text in texts if scan.holds and re2.search(pattern, text)]
        held += len(found)
        assert [t for t in found if scan.holds not in t.lower().translate(folded)] == []
    assert held > 1000
