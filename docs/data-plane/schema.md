# Schema Type System v2

The schema YAML SSoT is the dfe-schemas repo (the version-pinned `dfe-schemas`
wheel), registries included, and the engine keeps no copies.

---

This document is written for data subject matter experts -- people who
understand their data, their queries, and their retention requirements. You
do NOT need to be a ClickHouse expert. The schema system picks the codecs,
indexes, Nullable wrapping and type widths. You pick meaningful types and describe how your data will be queried.
The engine does the rest.

If you need a specific ClickHouse type that the primitives don't cover,
there's an escape hatch (`ch_override`). Most columns never need it.

---

## Design Principles

### A meta schema instead of a schema registry

A schema registry asks one question of every record at the door: does it match a registered schema and which version. DFE does not ask it. Every record is accepted as it arrives and lands whole in `_json` under the common header, so nothing is rejected or versioned on the way in. The schema question moves up one level. The common header carries what every table needs (timestamps, source, org, tags, partitioning, TTL), a meta schema per source names the fields worth a real column, and the engine turns the two into DDL. A field the meta schema does not name is still in `_json`, queryable, and can be promoted to a column later with no reindex ([data-evolution](../data-evolution.md)).

So there is **no schema registry** -- no CRUD service, no sync state, no
intermediate store. Two sources of truth exist, and that's it:

1. **Source YAML** -- the meta schema definition (what the schema should be)
2. **ClickHouse DDL** -- the deployed table (what the schema actually is)

The engine reads the Source YAML, generates DDL, and applies it to
ClickHouse. The loader reads the deployed table's columns and comments
from `system.columns` at runtime. There is nothing in between.

Schema changes flow one way, drawn in [schema-sync.md](schema-sync.md).
dfe-loader reads column types, comments and table metadata from
`system.columns` at runtime, never from the YAML. It caches them for
`schema.cache_ttl_secs`, so an applied change reaches it on the next refresh
([schema-sync.md](schema-sync.md)).

### Schema Format: YAML

Schema definitions are **YAML**. YAML supports structured data
(lists of attributes, nested overrides) and is consistent with the rest
of the Source definition format.

CSV is left for the enrichment files transform stages use
(e.g. GeoIP lookups, threat intelligence feeds, asset inventories).
These are data files, not schema definitions.

### Schema Lifecycle

The table lists each schema event and the DDL the engine runs for it.

| Event | Action |
| --- | --- |
| Source created | `CREATE TABLE` from the header and source schema |
| Schema field added | Engine generates `ALTER TABLE ADD COLUMN` |
| Index or TTL changed | Drop and re-add the index, or move the TTL |
| Source disabled | No DDL change -- table stays, no new data |
| Source deleted | Table preserved -- manual `DROP TABLE` if needed |

A changed column type is drift. It is applied only with `dfe schema apply --allow-drift` ([schema bootstrap](schema-bootstrap.md)).

The deployed ClickHouse table is authoritative. A change made to it directly is
reported as drift by the next schema plan or apply.

---

## The axes

A schema column definition has independent axes, each optional where it has a
default, plus the loader directive in `expr`:

```text
type + cardinality + attribute + use_case, with expr (the loader directive) and comment (prose)
```

---

## Schema Definition Format (YAML)

The common header columns come from the profile (`common-header/` in
dfe-schemas, see "Common Header Profiles" below). A meta schema declares the rest:

```yaml
# meta_schema.yaml
columns:
  - name: user_name
    type: string
    use_case: dimension
    expr: "@source: first(user_id/uid/id)"
    comment: "User identifier"

  - name: source_ip
    type: ip
    use_case: range
    expr: "@source: src_ip"

  - name: severity
    type: string
    cardinality: low
    use_case: dimension

  - name: message
    type: text
    use_case: word_search

  - name: event_id
    type: integer
    expr: "@source: event_id"

  - name: latency_ms
    type: float
    use_case: range
```

### Column Fields

The table lists each field of a column definition and whether it is required.

| Field | Required | Description |
| --- | --- | --- |
| `name` | Yes | Column name |
| `type` | Yes | Primitive type (see below) |
| `cardinality` | No | `low`, `high` or `unknown` (the default) -- see below |
| `attribute` | No | List of storage attributes (e.g. `[not_null]`) |
| `use_case` | No | Query pattern hint -- determines indexing (see below) |
| `default` | No | DEFAULT expression |
| `order` | No | Position in ORDER BY / PRIMARY KEY |
| `expr` | No | The loader directive (`@source: ...`), see below |
| `comment` | No | Human description. Never a directive |
| `ch_override` | No | Exact ClickHouse type -- bypasses primitive mapping |

Each field that reaches the table's SQL holds one thing: `default` one value, `ch_override` one type, `codec` one list of codecs, `index` one index, and a source's `engine` one engine with column names for its arguments. A text field holds up to 10,000 characters. A `default` that is more than a literal, a name or a call is written to the table in brackets. Saving or deploying anything else fails with a message naming the column and the field.

---

## Type Axis: Primitives

Primitives are **human-readable type names** that map to ClickHouse types
with sensible defaults. You don't need to know what `Int64` or `ZSTD(1)`
means -- pick the primitive that describes your data.

| Primitive | What It Is | Default ClickHouse Type |
| --- | --- | --- |
| `string` | Short-to-medium text (names, IDs, codes) | `String` |
| `text` | Large text (log messages, bodies, descriptions) | `String` |
| `integer` | Whole number (counts, IDs, event codes) | `Int64` |
| `float` | Decimal number (scores, latency, percentages) | `Float64` |
| `boolean` | True/false | `Bool` |
| `datetime` | Date and time with timezone | `DateTime64(3,'UTC')` |
| `timestamp` | Date and time, never null (ORDER BY and time columns) | `DateTime64(3,'UTC')` |
| `date` | Date only (no time component) | `Date` |
| `ip` | IP address (v4 or v6) | `IPv6` |
| `uuid` | Unique identifier (GUID, trace ID) | `UUID` |
| `json` | Structured/semi-structured data | `JSON` |
| `geo_point` | Latitude/longitude pair | `Point` |
| `enum` | Fixed set of allowed values, from `default` | `Enum8(...)` |
| `map` | String keys to string values, never null | `Map(LowCardinality(String), String)` |
| `vector` | Embedding of floats, never null | `Array(Float32)` |

### Why simplified primitives?

A data expert knows they have an "integer" column. They don't need to
decide between `Int8`, `Int16`, `Int32`, `Int64`, `UInt8`, `UInt16`,
`UInt32`, or `UInt64` -- that's 8 choices that require understanding
ClickHouse storage internals. The engine picks `Int64` because it covers
the vast majority of use cases without overflow risk.

If you need a narrower or unsigned type (performance-critical
high-volume tables), use `ch_override`:

```yaml
  - name: http_status
    type: integer
    ch_override: UInt16       # Override: HTTP status codes fit in UInt16
    use_case: dimension
```

### ClickHouse Type Override

When a primitive isn't sufficient, specify the exact ClickHouse type via
`ch_override`. When set:

- No automatic Nullable wrapping
- No automatic codec selection
- The type string is used verbatim in DDL
- Attributes are still applied if specified

```yaml
  - name: precision_ts
    ch_override: "DateTime64(6,'UTC')"
    comment: "Microsecond precision timestamp"

  - name: nested_data
    ch_override: "Nested(key String, value String)"

  - name: bitmap
    ch_override: "AggregateFunction(groupBitmap, UInt32)"
```

---

## ClickHouse Type Registry

The engine maintains a **canonical type registry** -- a YAML file that maps
each primitive to its ClickHouse implementation details. This is internal
to the engine (data SMEs don't edit it), but it's documented here for
completeness.

<details>
<summary>The primitives registry, <code>registries/types.yaml</code></summary>

```yaml
# dfe-schemas registries/types.yaml -- NOT edited by schema authors
primitives:
  string:
    ch_type: String
    codec: ZSTD(1)
    nullable: true

  text:
    ch_type: String
    codec: ZSTD(3)
    nullable: true

  integer:
    ch_type: Int64
    codec: ZSTD(1)
    nullable: true

  float:
    ch_type: Float64
    codec: ZSTD(1)
    nullable: true

  boolean:
    ch_type: Bool
    codec: LZ4
    nullable: false

  datetime:
    ch_type: "DateTime64(3,'UTC')"
    codec: "Delta, ZSTD(1)"
    nullable: true

  timestamp:
    ch_type: "DateTime64(3,'UTC')"
    codec: "Delta, LZ4"
    nullable: false         # Never null -- used in ORDER BY

  date:
    ch_type: Date
    codec: "Delta, ZSTD(1)"
    nullable: true

  ip:
    ch_type: IPv6           # Stores both v4 and v6
    codec: LZ4
    nullable: true

  uuid:
    ch_type: UUID
    codec: ~                # No codec (already compact)
    nullable: true

  json:
    ch_type: JSON           # Native ClickHouse JSON (v25.3+)
    codec: ZSTD(3)
    nullable: true

  geo_point:
    ch_type: Point
    codec: ZSTD(1)
    nullable: true

  enum:
    ch_type: "Enum8(...)"   # Values from `default` field
    codec: ZSTD(1)
    nullable: false

  map:                      # ClickHouse refuses Map and Array inside Nullable
    ch_type: "Map(LowCardinality(String), String)"
    codec: ZSTD(1)
    nullable: false

  vector:
    ch_type: "Array(Float32)"
    codec: ZSTD(1)
    nullable: false
```

</details>

### ClickHouse Type Overrides Catalogue

For users who need `ch_override`, these are the supported ClickHouse
types. The engine validates that `ch_override` values are in this
catalogue:

- Integers: `Int8`, `Int16`, `Int32`, `Int64`, `Int128`, `Int256`
- Unsigned: `UInt8`, `UInt16`, `UInt32`, `UInt64`, `UInt128`, `UInt256`
- Floats: `Float32`, `Float64`
- Decimal: `Decimal(P,S)`, `Decimal32(S)`, `Decimal64(S)`, `Decimal128(S)`
- Strings: `String`, `FixedString(N)`
- Dates: `Date`, `Date32`, `DateTime`, `DateTime64(P)`, `DateTime64(P,'TZ')`
- Boolean: `Bool`
- IP: `IPv4`, `IPv6`
- UUID: `UUID`
- JSON: `JSON`
- Geo: `Point`, `Ring`, `Polygon`, `MultiPolygon`
- Complex: `Array(T)`, `Map(K,V)`, `Tuple(...)`, `Nested(...)`
- Enum: `Enum8(...)`, `Enum16(...)`
- Special: `Dynamic`, `Variant(...)`, `AggregateFunction(...)`, `SimpleAggregateFunction(...)`

`GET /api/v1/schemas/vocabulary` serves what a schema form offers, read from this registry: the primitives, the index use cases with their labels and the names they replaced, the attributes, the cardinalities with their default, and the override types with the primitive each refines. A type that takes parameters carries a `template` such as `Decimal({precision},{scale})`, so a form builds the override text without knowing the type. A label the registry does not declare reads off the entry's name. The retired `lowcardinality` attribute is not offered: a column declares `cardinality`, and the vocabulary says a stored `lowcardinality` reads as `low`.

---

## Cardinality Axis

How many distinct values the column holds. One declaration, because it decides
two things that must agree: the storage wrapper, and whether `exact_match`
chooses `set(0)` or `bloom_filter`.

| Value | Storage | `exact_match` index |
| --- | --- | --- |
| `low` | `LowCardinality(...)` | `set(0)`, holding every distinct value exactly |
| `high` | plain | `bloom_filter`, bounded and probabilistic |
| `unknown` *(default)* | plain | `bloom_filter` |

`low` is dictionary encoding, which pays below about 10K distinct values.

`unknown` is the honest default. Nobody re-reviews a field that already looks
decided, so a column with nothing measured says so and gets the safe way to be
wrong.

An Elasticsearch index template does not carry cardinality, so an imported
column is `unknown`.

`attribute: [lowcardinality]` is the retired spelling and still reads as
`cardinality: low`. Declaring the two against each other is refused.

---

## Attribute Axis

Attributes modify how the type is stored. Specified as a **list** in
YAML -- multiple attributes can be combined:

| Attribute | What It Does |
| --- | --- |
| `lowcardinality` | Retired -- the old spelling of `cardinality: low` |
| `nullable` | Allows NULL, at a storage and query cost |
| `not_null` | Prevents NULL, overriding the primitive's default |
| `materialized` | Column computed on insert, not stored in source data |
| `alias` | Virtual column computed at query time |

Use `nullable` when NULL means something other than empty.

### Attributes Are Tied to Primitives

Like use cases, not every attribute applies to every type. The engine
enforces valid combinations:

| Attribute | Valid Primitives | Why |
| --- | --- | --- |
| `lowcardinality` | `string`, `text` | The two the registry allows it on |
| `nullable` | all | Any type can be nullable |
| `not_null` | all | Any type can be forced non-null |
| `materialized` | all | Computed on insert -- any type |
| `alias` | all | Computed at query time -- any type |

The registry is dfe-schemas `registries/types.yaml` (`attributes`). If you specify `lowcardinality` on a `json` column, the engine rejects it
at validation time.

### Nullability Defaults

Each primitive has a default nullability (defined in the type registry):

- Nullable by default: `string`, `text`, `integer`, `float`, `datetime`, `date`, `ip`, `uuid`, `json`, `geo_point`
- NOT null by default: `timestamp`, `boolean`, `enum`, `map`, `vector`

Override with `nullable` or `not_null` in the attribute list.

### Why nullable is not the default for everything

ClickHouse stores `Nullable(T)` as two columns -- the data column plus a
UInt8 bitmap tracking which rows are null -- so it costs storage and query
speed. Booleans and `timestamp` are non-null by default for this reason.

ORDER BY keys must not be Nullable. ClickHouse
refuses a Nullable column in a sorting key unless the merge-tree setting
`allow_nullable_key = 1` is enabled, and even with it on a null in the
sort key cripples index effectiveness. Rather than silently flip
`allow_nullable_key` on -- or fail the whole table -- the engine drops any
Nullable ORDER BY column from the sorting key and logs a warning. This
applies to `LowCardinality(Nullable(T))` too. To keep a column in the
ORDER BY, mark it `not_null` (or give it a DEFAULT, which also forces
non-null).

For payload columns where NULL means "not provided" (as opposed
to empty string or zero), Nullable is correct. Don't fight it -- just
keep it off your ORDER BY and high-filter columns.

### Examples

```yaml
# LowCardinality string, not nullable
  - name: category
    type: string
    cardinality: low
    attribute: [not_null]
    use_case: dimension

# Multiple attributes
  - name: region_code
    type: string
    cardinality: low
    attribute: [not_null]
    use_case: dimension

# Materialized column (computed from other columns at insert time)
  - name: day
    type: date
    attribute: [materialized]
    default: "toDate(_timestamp)"
```

---

## Use Case Axis

Use cases describe **how you query the column** -- not how it's stored.
The engine translates use cases into ClickHouse indexes and codecs in the
generated DDL. You don't need to know what a `set(0)` or a `text` index is --
pick the use case that matches your query pattern.

### Use Cases

A use case names the question you ask the column, never the ClickHouse index
that answers it. You declare the question. The engine picks the index, and can
pick a different one on a later ClickHouse without your schema changing.

| Use Case | The question | Example Columns |
| --- | --- | --- |
| `dimension` | I filter and group by this: `WHERE status = 'error'` | status, severity, region, org_id, category |
| `exact_match` | I look up specific values | trace_id, request_id, span_id |
| `range` | I query ranges, between, time windows: `WHERE latency > 100` | latency_ms, timestamp, bytes, risk_score |
| `word_search` | I search for whole words: `WHERE hasToken(message, 'error')` | message, log_body, description |
| `substring_search` | I search for fragments inside words | syslog_message, windows_event_data |
| `key_search` | I search the keys and values of a map column | attributes, labels |
| `similarity_search(<dims>)` | I find records similar to this one | embedding |
| *(empty)* | No index | raw payload, metadata |

A `substring_search` query reads `WHERE message LIKE '%connection refused%'`.

`similarity_search` is the one use case that takes an argument: ClickHouse needs
the vector's dimension count up front and cannot read it off the column. You
give it that, and the engine still picks the method and the distance metric.

A field you query often belongs in a typed column with a use case, not inside
`_json`. `_json` stores each value with its own type, row by row, so a path that
holds both strings and numbers breaks `=`, `IN` and the string functions at
query time, and no `_json` path has an index. Promoting the field fixes both:
see [Data evolution](../data-evolution.md#promote-see-it-then-give-it-a-column).

### Use Cases Are Tied to Primitives

Not every use case makes sense on every type. The engine enforces valid
combinations:

| Use Case | Valid Primitives | Why |
| --- | --- | --- |
| `dimension` | `string`, `integer`, `boolean`, `enum`, `ip`, `uuid` | Exact match -- needs discrete values |
| `exact_match` | `string`, `uuid`, `integer`, `ip` | Point lookups on identifiers and addresses |
| `range` | `integer`, `float`, `datetime`, `timestamp`, `date`, `ip` | Range queries -- needs orderable values |
| `word_search` | `string`, `text` | Token search -- only applies to text |
| `substring_search` | `string`, `text` | Substring matching -- only applies to text |
| `key_search` | `map` | The keys and values of a map column |
| `similarity_search` | `vector` | Nearest neighbours in an embedding space |

`exact_match` is for point lookups on high-cardinality identifiers, numeric ids and addresses.

If you specify `word_search` on an `integer` column, the engine rejects it
at validation time with a clear error.

### What the Engine Generates in the DDL

You don't need to know this to use the schema system. This section is for
engine developers and anyone curious about what happens behind the scenes. It
is what the engine emits today, on the ClickHouse the stack pins -- not part of the
vocabulary.

The table gives the index each use case generates and its granularity.

| Use Case | ClickHouse Index Generated | Granularity |
| --- | --- | ---: |
| `dimension` | `set(0)`, or `bloom_filter` on a Nullable column | 4 |
| `exact_match` | `set(0)` on `cardinality: low`, else `bloom_filter` | 4 |
| `range` | `minmax` | 4 |
| `word_search` | `text(tokenizer=splitByNonAlpha)` | 1 |
| `substring_search` | `text(tokenizer=ngrams(3))` | 1 |
| `key_search` | Two text indexes, over the keys and the values | 1 |
| `similarity_search(<dims>)` | `vector_similarity('hnsw', 'cosineDistance', <dims>)` | 100000000 |
| *(empty)* | No index | - |

- `dimension`: exact distinct values per granule.
- `exact_match`: the bloom filter is probabilistic, with false positives and no false negatives.
- `range`: stores min/max per granule.
- `word_search`: a native text index. Deterministic, no false positives, row-level filtering.
- `substring_search`: a character n-gram text index for substring matching.
- `key_search`: `text(tokenizer=array)` over `mapKeys(col)` and over `mapValues(col)`. A text index refuses a `Map` column itself so the keys and the values are indexed apart.
- `similarity_search`: one index per part. `hnsw` is the only method the pinned ClickHouse implements.

`word_search` and `substring_search` generate the GA
text index instead of the older bloom-filter based `tokenbf_v1` and
`ngrambf_v1`. The text index is deterministic (no false positives) and filters
at row level rather than granule level. Every table gets the text index.

Every index, partition and TTL clause comes from dfe-schemas, which owns the one
table renderer and the DDL catalogue (`registries/ddl.yaml`). The engine builds
a `TableSpec` from the source and calls it.

An index whose answer changes is dropped and added again on the next apply. The new index covers parts written or merged after that, and existing parts gain it on merge: there is no `MATERIALIZE INDEX`.

`word_search` and `substring_search` both use the text index but with
different tokenizers. `word_search` uses word-level tokenization
(`splitByNonAlpha`) -- good for searching whole words in log messages.
`substring_search` uses character n-grams -- good for fragments inside longer
strings, like partial hostnames or embedded error codes.

Retention (TTL): every time-series table gets a TTL, 90 days unless the
deployment sets `DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS` (`clickhouse.default_ttl_days`,
0 = no default) or an admin sets a console value (below). Precedence is the source's
`schema.ttl_days`, then the table's own dfe-schemas definition, then the console
value, then the deployment default. State tables (the
detection checkpoint, the engine's internal and hunt-coordination tables) keep
whatever their definition declares and never take the default. The schema apply refuses a changed TTL on one of the engine's own tables as drift rather than expiring rows at boot. An undeclared TTL never removes a live one. Shortening a TTL expires the rows
older than the new value.

Changing the default:

- An admin sets it with `PUT /api/v1/system/retention` (`system:write`, which only the `admin` role holds by default). `GET` reports the effective value, the console value and the deployment value. `null` clears it.
- The console value is committed to the deploy repo at `governance/settings/retention.yaml` (`default_ttl_days`) so it survives the loss of the engine and every change is an audited commit.
- The PUT stores the value and returns. A background pass then brings every table that follows the default to it, with `ALTER TABLE ... MODIFY TTL` (`REMOVE TTL` for 0). That covers the engine's own time-series tables and each deployed source's table.
- The pass holds the schema lease and renews it between tables. It runs after every change and at every start, and again until every table has the value, so a ClickHouse that is down when the value is stored takes it once it is back.
- It reads the console value once it holds the lease so the newest committed value wins. It applies nothing while that value or the deploy repo's remote cannot be read.
- Every later build, plan, deploy and boot reads the same value.

At every start the same pass brings the engine's own tables and every deployed source's table to the effective default. The schema apply still refuses a changed default on the engine's own tables as drift, and the pass then applies it, so a changed `DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS` reaches every table on the next start. `dfe schema plan` and `dfe schema apply` read the deployment settings, never the deploy repo, so while a console value is set they report the engine's time-series tables as TTL drift, and `dfe schema apply --allow-drift` rewrites those TTLs to the deployment default.

---

## Loader directives (`expr`)

A column's `expr` carries the `@` directive that tells dfe-loader how to fill it,
and `comment` the human description. Both land in the ClickHouse column COMMENT,
joined by ` - `.

### The directives dfe-loader parses

dfe-loader's parser (`src/column_meta/mod.rs`) knows six directives and skips any
other word:

| Directive | Purpose | Example |
| --- | --- | --- |
| `@source: field` | Copy from source data, with an optional `\| fallback` | `@source: timestamp \| now()` |
| `@source: first(a/b/c)` | First present field from a list | `@source: first(user_id/uid/id)` |
| `@renamed: field` | Source field path(s), the hand-written form of `@source` | `@renamed: logoriginal` |
| `@computed: expr` | A [CEL](https://cel.dev/) expression producing the value | `@computed: risk_score > 80` |
| `@default: value` | Substitute when the field is null or absent | `@default: unknown` |
| `@skip` | Leave the column out of the insert | `@skip` |
| `@coerce: category` | Override the type category for coercion | `@coerce: <category>` |

The CEL language is defined in the [CEL language definition](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md).

dfe-schemas also writes `@generated: <expr>` on a column ClickHouse fills from
its DEFAULT, such as `_uuid`. The loader does not parse it.

### Precedence

The loader's config cascade wins over a column COMMENT: per-table
`column_directives`, then global `column_directives`, then the COMMENT
(dfe-loader `src/column_meta/mod.rs`).

### Comments in DDL

These directives are emitted as ClickHouse column comments in the generated
DDL:

```sql
`_timestamp` DateTime64(3,'UTC') CODEC(Delta, LZ4)
    COMMENT '@source: timestamp | now() - Event timestamp from source data',
`user_name` Nullable(String) CODEC(ZSTD(1))
    COMMENT '@source: first(user_id/uid/id) - User identifier',
```

The loader fetches column comments from `system.columns` and builds its
per-table field mapping from them, under whatever its config cascade sets.

---

## Common Header Profiles

The common header is not one-size-fits-all. Different data types need
different system fields. Profiles define which common header fields to
inject:

The table gives the three profiles and what each is for. The fields each injects are listed under it.

| Profile | Use Case |
| --- | --- |
| timeseries (default) | Full event ingestion (logs, alerts, audit) |
| minimal | High-volume structured data (metrics, flow records) |
| passthrough | Transparent bridge, no timestamp injection |

- timeseries: `_timestamp_load`, `_timestamp`, `_timestamp_received`, `_uuid`, `_org_id`, `_source`, `_raw`, `_json`, `_tags`.
- minimal: `_timestamp_load`, `_timestamp`, `_uuid`, `_org_id`, `_json`.
- passthrough: `_timestamp_load`, `_uuid`, `_org_id`, `_json`.

### Common Header Names Are Reserved

A common header name belongs to the pipeline, not to the payload. When an
incoming record already carries one of these names at the top level, the
ingest side renames the payload's value to `<name>_original` and stamps its
own value under the name itself -- the loader routes on `_source`, and two
top-level keys of the same name make ClickHouse reject the whole record
rather than dead-letter it. `<name>_original` is never overwritten: a record
arriving with both the name and its `_original` (a replay, for instance)
keeps the `_original` it came with, and the colliding value is parked under
the next free `<name>_original_<n>` counting from 2.

For a schema author this means two things. A promoted column named after a
common header field will not receive the payload's value, and a payload field
you want to keep must be given a different name -- or read back from
`<name>_original`, which is a dynamic path in `_json` unless you promote it
explicitly.

### Profile Tied to Source

Each Source selects a profile via the `header.type` field:

```yaml
# sources/filebeat.yaml
header:
  type: timeseries              # Profile name
  version: 1.0.0                # Common header version (semver)
```

When a source is created with `header.type: timeseries`, the schema starts
as just the timeseries common header fields. Source-specific data columns
are added incrementally.

### Profile Versioning

Tables are tagged with profile metadata in the table comment:

```sql
COMMENT '@profile: timeseries | @profile_version: <header version> | @<table>_version: <schema version>'
```

The engine writes these tags on a source table (`DDLGenerator._table_comment`),
and dfe-schemas the first two on a header-composed manifest table.

Profile migrations (adding new common header fields) use `ALTER TABLE ADD
COLUMN` -- safe, non-destructive, and automated.

---

## The `all_sources` Merge Table

`dfe.all_sources` is a ClickHouse Merge table over `main` and each registered source's MergeTree table, so one Observe source reads every source's rows. Core manifest tables other than `main` (even under a source's name) and tables without `_org_id` are never members.

It declares `_timestamp_load`, `_timestamp`, `_timestamp_received`, `_uuid`, `_org_id`, `_source`, `_raw` and `_json`, typed as on `main`. A member lacking one reads its default: epoch 0 for a timestamp, NULL for a Nullable column. Every header profile has `_uuid`, which a hunt over `all_sources` stores as the matched record. `_raw IS NULL` misreads a member without `_raw`, since ClickHouse answers it from the `_raw.null` subcolumn while `optimize_functions_to_subcolumns` is on. Test `length(_raw)` or use `coalesce`. The virtual column `_table` names each row's member.

The engine rebuilds it after every source deploy or delete. At startup it rebuilds once the [schema bootstrap](schema-bootstrap.md) converges or is switched off, never after a failed pass. Each rebuild reads the registry as it stands then. Concurrent rebuilds in one engine fold into one. A deleted source leaves the members while its table stays.

Each rebuild applies the tenant row policy ([rbac-clickhouse.md](../control-plane/rbac-clickhouse.md)) to `all_sources` itself. Member tables keep their own policies, which also fence a read through it.

The engine registers it on every team as the Observe source `all_sources`, timed on `_timestamp_load` because `_timestamp` reads as epoch 0 for a passthrough member. Registration retries with a growing backoff until dfe-hyperdx accepts it (`src/dfe_engine/hyperdx/engine_sources.py`).

## The `dlq` Table

`dfe.dlq` holds the dead letters every app writes, kept 30 days. The engine registers it on every team as the HyperDX source `dlq`, timed on `_timestamp`, alongside `all_sources` and with the same retry. A source cannot take the name of a table the core manifest owns, such as `dlq` or `detection`, since its table would be that core table.

---

## Sigma views

Sigma rules use standard field names (`SourceIP`, `CommandLine`, `EventID`). A
source declares a `sigma` entry in its `views`, and the engine generates a view
that aliases its columns to those names, built by
`src/dfe_engine/fieldmap/remap_view.py` from the source's field map. The view and
its YAML are in [source-detections.md](source-detections.md), and the mapping
layer in [field-mapping.md](field-mapping.md).

---

## Elastic Index Template Converter

The Elastic/OpenSearch index template converter
(`src/dfe_engine/services/schema/elastic_schema_service.py`) generates a source
meta schema from a supplied Elastic template JSON, as YAML in the Source schema
format:

The template converter turns an Elastic index template into a source meta schema in YAML.

```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
    nodePlacementStrategy: BRANDES_KOEPF
    nodePlacementAlignment: BALANCED
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    span.edgeLabel:empty{display:none}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart LR
  accTitle: L4 Detail -- Elastic template conversion
  accDescr: An Elastic index template goes to the template converter, which maps Elastic types to primitives and analyzers to use cases. It writes a source meta schema in YAML, which a source definition then names.

  subgraph CONVERT["Convert"]
    direction LR
    template["<b>Elastic index template</b>"]
    converter["<b>Template converter</b>"]
    template --> converter
  end
  subgraph USE["Use"]
    direction LR
    schema["<b>Source meta schema</b><br/><span>YAML</span>"]
    source["<b>Source definition</b>"]
    schema --> source
  end
  CONVERT -->|writes| USE
  class template ext
  class converter,schema,source part
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style CONVERT fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style USE fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Elastic template conversion. The Elastic index template box comes from outside DFE.* Up: [Data plane](README.md).

The converter flattens the field hierarchy into columns and writes `name`,
`type`, `attribute`, `use_case` and a `comment` naming the Elastic type.

### Elastic -> Primitive Type Mapping

The table gives the primitive and use case the converter picks for each Elastic type.

| Elastic Type | Primitive | Use Case | Notes |
| --- | --- | --- | --- |
| `keyword`, `wildcard`, `version` | `string` | - | No use case: cardinality is unknown |
| `constant_keyword` | `string` | `dimension` | Bounded by definition |
| `text`, `match_only_text` | `text` | `word_search` | Searching for whole words |
| `long`, `integer`, `short`, `byte`, `unsigned_long` | `integer` | `range` | ch_override narrows if needed |
| `double`, `float`, `half_float`, `scaled_float` | `float` | `range` | - |
| `boolean` | `boolean` | `dimension` | - |
| `date`, `date_nanos` | `datetime` | `range` | - |
| `ip` | `ip` | `range` | - |
| `geo_point` | `geo_point` | - | - |
| `object`, `nested`, `flattened`, anything else | `json` (nullable) | - | - |

The converter is invoked when creating a Source from an existing Elastic
data source -- it bootstraps the schema so the user doesn't start from
scratch.

---

## Source-Scoped Entities

Beyond the schema itself, several other entities are scoped to a Source.
See [source-definition.md](source-definition.md) for the full Source definition.

### Rules and hunts

A rule is a detection condition on a source's table, and a hunt groups rules and
holds the schedule. Their files and fields are in
[source-detections.md](source-detections.md).

### Sigma Rules (converted)

Conversion is a beta behind `sigma.enabled`, default `false`, and has not yet run from feed to detection. Tracked in <https://github.com/hyperi-io/dfe-engine/issues/887>.

Sigma rules are converted to DFE Rules by propagation (`dfe_engine.sigma.propagation`, `convert_detection_to_where`).
The conversion produces a Rule definition with:

- SQL query generated from the Sigma detection logic
- Source determined by the Sigma `logsource` -> Source mapping
- Each field read from the source's own column or `_json` path
