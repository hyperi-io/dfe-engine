#  Project:      dfe-engine
#  File:         tests/support/caller_conditions.py
#  Purpose:      Conditions the caller-SQL guard refuses or accepts, for its unit and integration tests
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One table of conditions, checked without ClickHouse and then against a real one.

The conditions read a table with the columns ``host``, ``severity``, ``port``,
``seen``, ``_json`` and the statement words in :data:`STATEMENT_WORDS`. A second
table is always written ``ref.items``, so an integration test can put its own
database name in place of ``ref``.
"""

# A query ClickHouse reads as SELECT *, with the word SELECT left out.
QUERY_WITHOUT_SELECT = {
    "exists": "EXISTS(FROM ref.items WHERE id = 22)",
    "lower case": "exists(from ref.items where id = 22)",
    "after IN with a filter": "port IN (FROM ref.items WHERE id = 22)",
    "after IN with a limit": "port IN (FROM ref.items LIMIT 1)",
    "in doubled brackets": "port IN ((FROM ref.items WHERE id = 22))",
    "compared": "(FROM ref.items) = 22",
    "after ANY": "port = ANY(FROM ref.items)",
    "after NOT": "NOT(FROM ref.items)",
    "after BETWEEN": "port BETWEEN (FROM ref.items) AND 443",
    "with a named value": "(WITH 1 AS one FROM ref.items) = 22",
    "explained": "host IN (EXPLAIN SYNTAX FROM ref.items WHERE id = 22)",
    "quoted table": "EXISTS(FROM `ref`.`items` WHERE id = 22)",
    "table named in a string": "EXISTS(FROM 'items')",
    "table and alias that spell a type": "EXISTS(FROM double precision)",
    "table and alias that spell a clause": "port IN (FROM ref.group by)",
    "after a comment": "EXISTS(/* all */ FROM ref.items WHERE id = 22)",
    "inside a call that takes FROM": "trim(BOTH ' ' FROM toString((FROM ref.items))) = '22'",
}

# Text ClickHouse and sqlglot split into different tokens.
READ_TWO_WAYS = {
    "typographic quotes round a bracket": "host != \u2018(\u2019 ) OR ( host != \u2018)\u2019",
    "typographic quotes round a call": "\u201cin\u201d(port, ref.items)",
    "zero-width space before a bracket": "in\u200b(port, ref.items)",
    "zero-width space after a keyword": "port IN (SELECT\u200bid FROM ref.items WHERE id = 22)",
    "word joiner after IN": "port IN\u2060ref.items",
    "byte order mark after IN": "port IN\ufeffref.items",
    "no-break space": "port\u00a0= 22",
    "vertical tab": "port\x0b= 22",
    "NUL": "port\x00= 22",
    "dollar tag at the end of a name": (
        "(1 AS a$x$) AND port IN (SELECT id FROM ref.items) AND (1 AS b$x$)"
    ),
    "dollars at the end of a name": "(1 AS a$$) ) OR ( (1 AS b$$)",
    "dollar-quoted string": "host = $$web$$",
    "slashes for a comment": "port = 22 // (\n ) OR (port = 22 // )\n",
    "comment in a comment": "port = 22 /*/**/ ( /**/*/ ) OR ( port = 22 /*/**/ ) /**/*/",
    "template braces before a comment": "port = 22 {{--(\n)",
    "template comment": "port = 22 {# ( #}",
    "bar between minuses": "port -|--(\n)",
    "number from its point into a word": ".1IN ref.items",
    "number with an open exponent": "port > 1e--(\n",
    "word starting with a digit": "1in(port, ref.items)",
    "escape in a hex literal": "host = x'\\''",
    "backslash": "port = 22 \\G",
}

# A refused function given by its name, which ClickHouse then calls.
FUNCTION_BY_NAME = {
    "array function": "arrayMap(file, [host]) = ['a']",
    "map function": "mapFilter(notIn, map('a', 'b')) = map('a', 'b')",
    "in brackets": "arrayMap((file), [host]) = ['a']",
    "quoted": "arrayMap(`file`, [host]) = ['a']",
    "with an alias": "arrayMap((file AS reader), [host]) = ['a']",
    "model call": "arrayMap(aiGenerate, [host]) = ['a']",
    "column modifier": "COLUMNS('^host$') APPLY(file) = 'a'",
    "column modifier without brackets": "'a' = COLUMNS('^host$') APPLY file",
}

REFUSED = {**QUERY_WITHOUT_SELECT, **READ_TWO_WAYS, **FUNCTION_BY_NAME}

# Words that start a statement, each also a column of the table.
STATEMENT_WORDS = ["alter", "comment", "fetch", "grant", "rename", "revoke", "show", "system"]

# Conditions over the row alone.
ACCEPTED = {
    "accented text": "host = 'café'",
    "typographic quotes in a string": "host != '\u2018web\u2019 (\u201c1\u201d)'",
    "zero-width space in a string": "host != 'a\u200bb'",
    "path in a string": "host != 'C:\\\\Users\\\\Zoë\\\\$Recycle.Bin'",
    "url in a string": "host != 'https://example.com/a//b#c'",
    "accented text in a comment": "port = 22 -- naïve",
    "block comment": "port = 22 /* why (not */",
    "hash comment": "port = 22 # why (not\n",
    "dollar in a quoted name": "_json.`$ref` IS NULL",
    "path segment starting with a digit": "toString(_json.4xx) = ''",
    "path segment named from": "toString(_json.from) = ''",
    "quoted path segment": "toString(_json.`from`.addr) = ''",
    "extract": "extract(YEAR FROM seen) > 2000",
    "trim": "trim(BOTH ' ' FROM host) = 'own'",
    "substring": "substring(host FROM 1 FOR 2) = 'ow'",
    "is distinct from": "severity IS DISTINCT FROM host",
    "is not distinct from": "port IS NOT DISTINCT FROM 22",
    "numbers": "port > 1.5 AND port > .5 AND port < 1e5 AND port < 0xffff AND port < 1_000",
    "division": "port / 2 = 11 AND 4/2 = 2",
    "hex literal": "host != x'6f77'",
    "hex literal after IN": "host NOT IN (x'af') AND host NOT IN (x'')",
    "type spelt in two words": "CAST(port AS DOUBLE PRECISION) = 22",
    "lambda over a column": "arrayExists(z -> z = 22, [port])",
    "function by its name": "arrayMap(lower, [host]) = ['own']",
    "string after an array function": "arrayStringConcat([host], 'file') = 'own'",
    "map of a refused name": "map('region', host)['region'] = 'own'",
    "values after IN": "severity IN ('high', 'critical') OR port IN(22, 443)",
}
ACCEPTED |= {f"{word} as a column": f"{word} = 1 AND port = 22" for word in STATEMENT_WORDS}
ACCEPTED |= {f"{word} before IN": f"{word} IN (1, 2)" for word in STATEMENT_WORDS}
