<!--
  Project:   dfe-engine
  File:      docs/data-plane/source-definition.md
  Purpose:   The source YAML field by field, and what a write is validated against
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# The source definition

One YAML file per source, and it carries the whole stream: identity, where the
records come from, whether they are transformed, the table they land in, and
the standard views they expose. What a Source IS lives in
[source.md](source.md). This is the file itself.

## A full source

<details>
<summary>The full source YAML, <code>sources/filebeat.yaml</code></summary>

```yaml
# Example: sources/filebeat.yaml
source: filebeat                        # The _source label -- immutable identifier
display_name: Filebeat
description: Elastic Filebeat log collector
# from_catalogue_item: okta             # Catalogue entry name. Omitted when the source was written by hand
# from_catalogue_intake: beats          # The one intake selected for that entry, omitted when the source takes every one it lists: beats | receiver | fetcher | hyperi_agent | edge_integration_linux | edge_integration_macos | windows_event
state: active                           # active | dormant | disabled (see source-registry.md)

# --- Flow (optional; see source-flow.md) ---
transport: bus                          # bus (a broker holds records between stages) | direct (gRPC,
                                        # nothing stored). Omit to take the deployment default
archive: false                          # Keep the raw record as it arrived. On the bus the archiver
                                        # reads the landing topic; on direct it is sent the record
                                        # by the receiver, so a fetched record, in its own source or
                                        # routed to another, is archived only on the bus

# --- Header ---
# Common schema header. A new source starts as JUST this header -- the common
# fields for the selected type and version. Source-specific fields are added
# incrementally.
header:
  type: timeseries                      # Profile name (timeseries, minimal, passthrough)
  version: 1.0.0                        # Common header version (semver)

# --- Origin: receiver match or when, OR fetcher, OR external (exactly one) ---
# A receiver-based source is identified by the always-present receiver pool:
# the receiver evaluates match rules and sets _source in the JSON payload.
match:
  field: tags.collector.type            # Dotted path into the incoming JSON payload
  operator: equals                      # equals (default) | not_equals | exists | includes | starts_with | ends_with
  value: filebeat                       # Operand (unused when operator is exists or always)
  # `always` matches every record and is reserved for the `main` source,
  # which is how the main flow is defined - see source-flow.md.
# A match may instead group tests, nested up to four deep, and negate any of them:
# match:
#   all:
#     - {field: data_stream.dataset, value: cisco_ios.log}
#     - any:
#         - {field: agent.type, value: filebeat}
#         - {field: agent.type, value: elastic-agent}
#     - {field: event.dataset, operator: exists, negate: true}
# Or carry a CEL Fast condition in place of match:
# when: "data_stream.dataset == 'cisco_ios.log' && agent.type == 'filebeat'"

# --- Compatibility profiles (optional) ---
# Unset binds the deployment's list, [] binds none.
# compat_profiles:
#   - profile: elastic-agent
#     opt_in: [org-namespace]           # Rows the profile leaves off until a binding names them
# aliases:                              # Per profile, the values its lookup maps to this source
#   elastic-agent: [cisco_ios.log]

# A fetcher-based source has no match rule. The engine deploys one dfe-fetcher
# instance named for the source, with this stanza compiled into it, when the
# source is active and deployed, and removes it when the source is not.
# A source is ONE connector type across as many connections as it likes -- one
# schema per source is what keeps its table to one set of columns -- so a second type is
# refused on the write and again when the fetcher config is composed.
# `topic: own` needs a schema (meta_schema, derived_schema or additional_fields),
# because a source with none can never deploy. The write is refused until the
# topic is `main` or a schema is defined.
# fetcher:
#   source_type: okta                   # A family the deployed fetcher ships (apps.yaml source_types)
#   topic: own                          # own: this source's topic and table | main: the shared main topic and table
#   config:                             # The fetcher's own per-type stanza, verbatim
#     tenant_url: https://example.okta.com
#     credential_secret: vault:kv/dfe/okta:token       # never a literal. vault:/bao:/openbao: take <mount>/<path>:<key>, first segment the mount; env: takes a variable name and file: a path, neither with a :key
#     services:
#       - name: system_log
#     interval_secs: 300
#   routes:                             # Fetched records that belong to ANOTHER source
#     - match: {field: eventType, operator: starts_with, value: policy.}
#       source: okta-policy             # Their landing, table and transform, not this source's
#   org: acme                           # The registered org every fetched record belongs to, unset is your org (unassigned while none is named)

# An external source is written by the customer's own pipeline, which produces to
# <source>_land past the receiver. Bus only. See external-pipelines.md.
# external:
#   credential_ref: vault:kv/acme/kafka/vector   # A reference only: vault:, bao:, openbao:, env: or file:
#   org: acme                           # The registered org its records belong to, unset is your org (unassigned while none is named)
#   allowed_org_ids: []                 # Further tenant ids a record may keep in _org_id, any other is replaced
#   allowed_sources: []                 # Further sources a record may keep in _source, any other is replaced

# --- Topics (derived, not configured) ---
# topic_land: filebeat_land             # Auto: {_source}_land
# topic_load: filebeat_load             # Auto: {_source}_load (only if transform exists)

# --- Transform (optional) ---
# If present, records flow _land -> transform -> _load; if absent, _land -> loader.
transform:
  engine: vector                        # A catalogued transform app, by engine name (apps.yaml)
  variant: filebeat.okta.default        # The compiled-in program, where the app offers a catalogue
  # mode: agentless                     # elastic only: detect each event's program, take no variant
  # detect:                             # agentless only, all optional
  #   unmatched: fallback               # passthrough (default), fallback or stop
  #   fallback: filebeat.cisco_asa.default   # registry name, required exactly when unmatched is fallback
  #   candidates: []                    # registry names detection may name, empty means every source
  # conf:                               # elastic only: settings the program reads, set as _conf on each event
  #   tz_offset: "+10:00"
  #   tz_map: [{tz_short: AEST, tz_long: Australia/Sydney}]
  config_file: /etc/vector/filebeat.yaml
  env: {}                               # Per-transform ENV overrides
  files: []                             # Enrichment files (CSV, MMDB)
# engine: external reads _land in dfe-external-<source> and writes _load with the
# customer's own pipeline. It takes none of the keys above, only the four that
# `external` takes (credential_ref, org, allowed_org_ids, allowed_sources).

# --- Views (optional) ---
# Naming-standard views this source exposes (sigma, ecs, cim, ocsf).
# One entry per standard; inline custom_mappings WIN over the field_map pin.
views:
  - standard: sigma
    field_map: sigma/windows            # FieldMap registry pin ("standard/name" or bare name)
    taxonomy: windows                   # Sigma logsource product binding (sigma views only)
    log_sources:                        # Which events a Sigma log source means here (sigma-rules.md)
      - category: process_creation      # These hosts log it as Security 4688 alone
        where: [{winlog.channel: Security, event.code: 4688}]
    rule_standard: ecs                  # Naming its rules follow (sigma views only), unset = fieldmap.default_standard
    custom_mappings:                    # Per-source overrides (win over field_map)
      CommandLine: command_line

# --- Schema (mandatory) ---
# The source owns its ClickHouse table schema: one source = one table = one schema.
schema:
  meta_schema: meta/beats/filebeat      # Base field definitions, a dfe-schemas path
  meta_schema_version: 1.0.0
  # derived_schema: derived/<group>/<name>   # Column SELECTION from the meta schema (optional)
  # derived_schema_version: 1.0.0            # Unset follows the derived schema's own current
  # additional_fields: additional/<group>/<name>   # Extra fields, indexes (optional)
  ttl_days: 90                          # Data retention
  engine: MergeTree                     # Base variant only (MergeTree, ReplacingMergeTree(...), ...)
                                        # The Replicated prefix is added at DDL time
```

</details>

`match.field` is a dotted path into the record as it arrives, which is what the
receiver's router splits on. It is not a ClickHouse column reference: a
`_json.` prefix would be read as a first path segment that no payload has.

`ttl_days` is optional. A source that leaves it unset gets the deployment
default (the admin's console value, else `DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS`, 90 days shipped, 0 = none). A value
here wins over that default and over the table's dfe-schemas definition. The
next schema apply moves an existing table onto a changed value with `ALTER
TABLE ... MODIFY TTL`, and shortening it expires the rows older than the new
value.

`derived_schema` NARROWS. The table's columns become the names its
`select` list carries, in that order, after the common header, then any column
promoted out of `_json` since the list was written. A name the base
meta schema does not define is a hard error, never an appended column, and
`index` is the only per-column key it may set -- `type`, `expr`, `comment` and
`attribute` all resolve from the base. `additional_fields` is still the append
layer. A derived schema also carries `capture_json` and `capture_raw` for this
table, both on by default. Turning them off tells dfe-loader to stop populating
`_json` and `_raw` without removing either column. Its CRUD surface is
`/api/v1/schemas/definitions/derived/<group>/<name>`.

A write carrying the 2.1 keys `sigma`, `mapping_standards` or `field_mappings` is
rejected with a "removed in 2.2" error. Declare naming-standard views under `views`.

The smallest source that works:

```yaml
source: syslog
display_name: Syslog
match:
  field: tags.collector.type
  value: syslog
header:
  type: timeseries
  version: 1.0.0
schema:
  ttl_days: 90
```

No fetcher, no transform. The receiver matches and routes to `syslog_land`, the
loader picks it up and inserts into `{db}.syslog` using the common timeseries
header schema. Fields are added incrementally later.

## Schema ownership

Each source owns exactly one ClickHouse table. Its columns come from the common header, then the meta or derived schema, then the additional fields.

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
flowchart TB
  accTitle: L4 Detail -- Source table columns
  accDescr: The source table takes the common header profile's columns first. Then it takes the meta schema's columns, narrowed by the derived schema when there is one. Then it takes the additional fields.

  subgraph cols["Columns, in order"]
    direction LR
    header["<b>Common header</b>"] ~~~ meta["<b>Meta schema</b><br/><span>or its derived selection</span>"] ~~~ additional["<b>Additional fields</b>"]
  end

  table[("<b>Source table</b>")]

  cols --> table
  class table store
  class header,meta,additional part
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
  style cols fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Source table columns. Read the columns left to right.* Up: [Data plane](README.md).

With no derived schema the table takes every meta schema column.

The type registry (dfe-schemas `registries/types.yaml`) maps primitives to ClickHouse types
and is global, not per-source. The schema section feeds `SchemaBuilderV2`
(`src/dfe_engine/schema/schema_builder_v2.py`). Create and migrate
are triggered from the source's state rather than from a standalone
schema config.

```yaml
# meta_schema.yaml example (excerpt)
columns:
  - name: user_name
    type: string
    use_case: dimension
    expr: "@source: first(user_id/uid/id)"
    comment: "User identifier"
  - name: source_ip
    type: ip
    use_case: range
  - name: message
    type: text
    use_case: word_search
```

The loader directive in `expr` and the prose in `comment` land together in the
ClickHouse column COMMENT. The
full type system, the primitive-to-ClickHouse mapping and the use cases are in
[schema.md](schema.md).

| Source event | Schema action |
| --- | --- |
| created / active | `CREATE TABLE IF NOT EXISTS` (idempotent) |
| schema YAML updated | the schema applier adds columns and moves the TTL |
| dormant | none, the table is retained |
| disabled | none, routing and transforms turn off |
| deleted | none, the table is retained |

- schema YAML updated: the schema applier (`src/dfe_engine/schema/applier.py`) adds the columns the table lacks with their indexes and moves its TTL.
- dormant: the table is retained, pre-positioned for reactivation.
- disabled: routing and transforms turn off. The table and its data stay.
- deleted: the table is retained. Drop it by hand if the data is not wanted.

Migrating off Elastic starts from the index template rather than from nothing:
the converter maps Elastic types to primitives and analyzers to use cases and
emits the schema YAML, which the source then names. The mapping table is in
[schema.md](schema.md).

## What a write is validated against

The table names each thing a write is validated against and the rule in brief. The fetcher rules and the flow, transform, catalogue and schema rules have their own sections below. The label rule is `_SOURCE_PATTERN` in `src/dfe_engine/source/models.py`.

| What | Rule |
| --- | --- |
| `_source` label | Unique, a valid label, up to 40 chars |
| match rule | No conflict across non-disabled sources |
| match and `when` | Compile under the receiver's [CEL](https://cel.dev/) Fast profile |
| compatibility profiles | Each binding names a stored profile |
| fetcher route | Must not name its own source |
| fetcher connector type | One type per source |
| flow | Runnable here |
| transform | Engine is one the app manifest catalogues |
| transform mode and detect | Only for an app that declares them |
| transform conf | Only for an app that declares `conf_path` |
| catalogue entry | Intake, variant and source name are legal |
| schema | Files exist and pass `SchemaBuilderV2` validation |

- `_source` label: unique and up to 40 chars. It starts with a lowercase letter, ends with a lowercase letter or digit and holds only lowercase letters, digits and hyphens.
- match rule: no conflict across non-disabled sources (an identical match or `when`). A dormant source HOLDS its match, only disabling releases it.
- match and `when`: compile to rows scalo.rules accepts under the receiver's [CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) Fast profile, at most 32 of them, else 422 `invalid_rule` with each problem's field and span. `always` only on the reserved `main` source.
- compatibility profiles: each binding names a stored profile, a version it publishes and only opt-in rows it offers. There is one version of a profile per deployment and every alias is unique per profile across non-disabled sources (409 `alias_conflict`).

## Fetcher write rules

- fetcher route: must not name its own source and compares one field with `equals`.
- fetcher connector type: one type per source, however many connections it polls. The refusal names the source and the types.

The connector-type rule is the source-schema alignment, enforced: one source is
one schema, so it is one type, and the many connections of that type - accounts,
tenants, regions, each with its own credential - all land in the one table.
`DFE_ENGINE_SOURCE_ALLOW_MIXED_FETCHER_TYPES=true` (`source.allow_mixed_fetcher_types`)
turns the enforcement off for a deployment that knowingly wants a mixed fetcher,
and past that dial there is no suite support, no schema alignment,
and dfe-fetcher's own many-to-many semantics apply to what lands in the table.

## Flow, transform, catalogue and schema write rules

- flow: runnable here, meaning the deployment offers the transport and every app in the flow carries it.
- transform: the engine must be one the app manifest catalogues (`vrl`, `vector`, `elastic`).
- transform mode and detect: `mode` and `detect` only for an app whose manifest declares `mode_path` and `detect_path` (`elastic`). `detect` only with `mode: agentless`, which takes no `variant`. `detect.fallback` is required when `unmatched` is `fallback` and refused otherwise. `candidates` holds distinct non-blank names.
- transform conf: `conf` only for an app whose manifest declares `conf_path` (`elastic`), at most 16 KiB serialised and 16 levels deep, where a key named `secret`, `password`, `token`, `api_key` or `client_secret` is taken only at the top level, holding a reference (`file:PATH` or `env:NAME`). The app refuses, at start, a key its variant never reads.
- catalogue entry: the intake must be one the entry arrives by. The variant must be one it compiles to and not one a mounted contract of the deployed transform leaves out (refused as `missing_variant`). The source name must be a legal label.
- schema: files exist and pass `SchemaBuilderV2` validation and carry `_source` as a column (injected if missing).
