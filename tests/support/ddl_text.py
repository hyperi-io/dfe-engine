#  Project:      dfe-engine
#  File:         tests/support/ddl_text.py
#  Purpose:      Column text the engine refuses or accepts in DDL, for unit and integration tests
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One table of column text, checked on each way in and against a real ClickHouse."""

# (field, value), each more than the one thing its field holds.
REFUSED_TEXT = {
    "codec, a second statement": ("codec", "ZSTD(1)); SELECT 1; SELECT (1"),
    "codec, a separator": ("codec", "ZSTD(1); SELECT 1"),
    "codec, a comment": ("codec", "ZSTD(1) --"),
    "codec, a second clause": ("codec", "ZSTD(1)) TTL now("),
    "codec, words after it": ("codec", "ZSTD(1) TTL now()"),
    "codec, an expression": ("codec", "ZSTD(1 + 1)"),
    "codec, a query": ("codec", "ZSTD((SELECT 1))"),
    "codec, a string": ("codec", "'n'"),
    "codec, two names": ("codec", "ZSTD LZ4"),
    "codec, another change to the table": (
        "codec",
        "NONE), DELETE WHERE (1), ADD COLUMN other String CODEC(NONE",
    ),
    "index, a second statement": ("index", "minmax; SELECT 1"),
    "index, a second index": ("index", "minmax, INDEX other name TYPE minmax"),
    "index, a query": ("index", "set((SELECT count() FROM ref.items))"),
    "index, a query without SELECT": ("index", "set((FROM ref.items))"),
    "index, a call out": ("index", "text(preprocessor = url('http://203.0.113.9/'))"),
    "index, a granularity expression": ("index", "minmax GRANULARITY 1 + 1"),
    "index, words after it": ("index", "minmax GRANULARITY 1 SETTINGS x"),
    "type, a second statement": ("ch_override", "Enum8('a' = 1)); SELECT 1; SELECT (1)"),
    "type, a second column": ("ch_override", "Array(String), other Array(String)"),
    "type, a second column's default": (
        "ch_override",
        "Tuple(a String), other String DEFAULT concat('a', 'b')",
    ),
    "type, a default": ("ch_override", "Array(String) DEFAULT array(1)"),
    "type, an open string": ("ch_override", "DateTime64(3,'UTC\\')"),
    "default, blank": ("default", "  "),
    "default, a column comment": ("default", "1 COMMENT 'a'"),
    "default, a time to live": ("default", "1 TTL now()"),
    "default, a codec": ("default", "1 CODEC(NONE)"),
    "default, a codec after a column named interval": ("default", "interval CODEC(NONE)"),
    "default, a clause after a column named if": ("default", "if TTL now()"),
    "default, a position after a column named if": ("default", "if AFTER id"),
    "default, a clause read as an interval": ("default", "interval TTL y"),
    "default, a position": ("default", "1 FIRST"),
    "default, a second default": ("default", "1 MATERIALIZED 2"),
    "default, a null clause": ("default", "1 NOT NULL"),
    "default, a collation": ("default", "'a' COLLATE 'en'"),
    "default, an alias": ("default", "1 AS other"),
    "default, a comment": ("default", "1 --"),
    "default, a comment before it": ("default", "/* one */ 1"),
}

# (field, value) as real schemas write them, and the shapes ClickHouse documents.
ACCEPTED_TEXT = {
    "codec, one": ("codec", "ZSTD(3)"),
    "codec, a chain": ("codec", "Delta(8), ZSTD(1)"),
    "codec, no arguments": ("codec", "DoubleDelta,LZ4"),
    "codec, none": ("codec", "NONE"),
    "default, a call": ("default", "now64(3)"),
    "default, a string": ("default", "'it\\'s; (c)'"),
    "default, a null check": ("default", "id IS NOT NULL AND NOT isNull(id)"),
    "default, a cast": ("default", "CAST(id + 1 AS String)"),
    "default, an interval": ("default", "toString(now() - INTERVAL 1 DAY)"),
    "default, a lambda": ("default", "toString(arrayMap(x -> x + 1, [id])[1])"),
    "default, a join": ("default", "toString(id) || 'a'"),
    "default, a case": ("default", "CASE WHEN id > 1 THEN 'a' ELSE 'b' END"),
    "index, bare": ("index", "minmax"),
    "index, with granularity": ("index", "minmax GRANULARITY 4"),
    "index, a rate": ("index", "bloom_filter(0.01) GRANULARITY 1"),
    "index, several arguments": ("index", "tokenbf_v1(32768, 3, 0) GRANULARITY 1"),
    "index, a tokenizer": ("index", "text(tokenizer = splitByNonAlpha)"),
    "index, a tokenizer with arguments": ("index", "text(tokenizer = ngrams(3)) GRANULARITY 1"),
    "index, a list argument": ("index", "text(tokenizer = splitByString([', ', ';']))"),
    "type, an enum": ("ch_override", "Enum8('a, b' = -1, 'it\\'s; (c)' = 2)"),
    "type, nested": ("ch_override", "Array(Tuple(name String, size UInt64))"),
    "type, a map": ("ch_override", "Map(LowCardinality(String), String)"),
    "type, a time zone": ("ch_override", "DateTime64(3,'UTC')"),
}
