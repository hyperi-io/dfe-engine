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

# A value given each name the engine's own conditions and copied columns use, in each
# form ClickHouse reads. Every row matches ``host = 'web'``.
_NAMED_VALUES = {
    "_org_id": "'own'",
    "_timestamp_load": "now64(3)",
    "_timestamp": "now64(3)",
    "_uuid": "generateUUIDv4()",
    "_json": '\'{"org":"own"}\'::JSON',
    "main": "CAST(tuple('own'), 'Tuple(_org_id String)')",
}
SCOPE_TEXT = {
    f"{name}, {form}": f"host = 'web' OR {condition.format(value=value, name=name)}"
    for name, value in _NAMED_VALUES.items()
    for form, condition in (
        ("with AS", "isNull(({value} AS {name}))"),
        ("quoted", "isNull(({value} AS `{name}`))"),
        # ClickHouse takes an alias without AS in a call such as CAST.
        ("without AS", "isNull(CAST({value} {name}, 'String'))"),
        ("quoted without AS", "isNull(CAST({value} `{name}`, 'String'))"),
    )
}

# The other places an alias can stand, whether or not sqlglot can parse them.
ALIASED = {
    "at the end": "port = 22 AS web",
    "at the end, without AS": "port = 22 web",
    "in a call": "lower(host AS web) = 'own'",
    "in a list": "port IN (22 AS ssh, 443)",
    "in an array": "has([22 AS ssh], port)",
    "in a lambda": "arrayExists(z -> (z AS web) = 22, [port])",
    "in a column modifier": "tuple(* REPLACE(host AS web)) = tuple(*)",
    "in a CAST beside its type": "CAST(host AS web AS String) = 'own'",
    "in a CAST with its type quoted": "CAST(host AS web, 'String') = 'own'",
    "in an array in a CAST": "CAST([port AS web] AS Array(UInt16)) = [22]",
    "after a type": "(host::String web) = 'own'",
    "after a call": "(lower(host) web) = 'own'",
    "after a path": "(_json.host web) = 'own'",
    "after a path ending in a word": "trim(_json.zone web) = 'own'",
    "after a tuple element": "trim(tuple(host).1 web) = 'own'",
    "after another interval's unit": "seen > now() - INTERVAL 5 DAY AND trim(host day) = 'own'",
    "after an index": "(splitByChar('.', host)[1] web) = 'own'",
    "after NULL": "(NULL web) IS NULL",
    "after CASE": "(CASE WHEN port = 22 THEN 1 END web) = 1",
    "after an interval": "seen > now() - (INTERVAL 5 DAY web)",
    "in a lookup": "port IN (SELECT id AS web FROM ref.items)",
}
# Where ClickHouse takes an alias without AS, and a word sqlglot reads as a keyword is a name.
ALIASED |= {
    f"{word} in {call.split('(')[0]}": call.format(word=word)
    for word in ("web", "date", "json", "view", "`end`")
    for call in (
        "CAST(host {word} AS String) = 'own'",
        "CAST(host {word}, 'String') = 'own'",
        "CAST(host, 'String' {word}) = 'own'",
        "CAST(1 {word} + 1 AS String) = 'own'",
        "substring(host {word} FROM 1) = 'own'",
        "substring(host, 1 {word}) = 'own'",
        "position(host, 'own' {word}) = 1",
        "extract(DAY FROM seen {word}) = 1",
        "trim(BOTH 'x' {word} FROM host) = 'own'",
        "trim(host {word}) = 'own'",
        "dateAdd(DAY, 1 {word}, seen) > seen",
        "dateDiff('day', seen {word}, seen) > 1",
        "overlay(host {word} PLACING 'x' FROM 1) = 'own'",
        "port IN (SELECT id {word} FROM ref.items)",
    )
}

# Words that follow a value and name nothing.
UNALIASED = {
    "an interval's unit": "seen > now() - INTERVAL 5 MINUTE",
    "an interval's unit after a bracket": "seen > now() - INTERVAL (1 + 1) DAY",
    "an interval's unit after a string": "seen > now() - INTERVAL '5' HOURS",
    "an interval in a CAST": "CAST(seen - INTERVAL 5 DAY AS String) = ''",
    "a trimmed column": "trim(BOTH host FROM host) = ''",
    "an overlaid column": "overlay(host PLACING date FROM 1 FOR 2) = 'own'",
    "a time zone": "seen AT TIME ZONE 'UTC' > seen",
    "a part of a date": "extract(DAY FROM date) = 1",
    "columns named like types": "date = '2026-01-01' AND NOT json AND text BETWEEN uuid AND view",
    "a NULL test": "host IS NOT NULL AND port IS NULL",
    "a distinct test": "host IS NOT DISTINCT FROM text",
    "a list from a column": "port IN (22, 443) AND port GLOBAL NOT IN (1, 2)",
    "an operator word": "port MOD port = 0 AND port DIV 2 = 11",
    "a regular expression": "host REGEXP host",
    "a CAST": "CAST(host AS LowCardinality(String)) = 'own'",
    "a CAST in a CAST": "CAST(CAST(port AS String) AS UInt16) = 22",
    "a type with named parts": "CAST(tuple(1, 'x') AS Tuple(port UInt16, host Nullable(String))).1 = 22",
    "a type with nested parts": "_json.a::Array(Tuple(seen Date, at Map(String, IPv4))) = []",
    "a CASE": "CASE port WHEN port THEN port ELSE port END = 22",
    "a CASE over a column named like a type": "CASE date WHEN date THEN date ELSE date END = date",
    "a lookup": "port IN (SELECT id FROM ref.items WHERE id > 1)",
}

# Conditions a rule may hold that read the source's columns by other names. ``{db}`` is its database.
ORDINARY_SCOPE_TEXT = {
    "table.column": "main.host = 'web'",
    "db.table.column": "`{db}`.main.host = 'web'",
    "a materialized column": "host_upper = 'WEB'",
    "an alias column": "host_lower = 'web'",
    "a column named like the row alias": "dfe_row_name = 'web'",
    "the org column": "_org_id != '' AND host = 'web'",
    "a lookup of the same table": (
        "host IN (SELECT host FROM `{db}`.main WHERE _org_id = 'other' AND host = 'web')"
    ),
}
