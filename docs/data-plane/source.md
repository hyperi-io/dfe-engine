# Source - the top-level data abstraction

A Source is one distinct stream of events entering the platform -- `filebeat`,
`syslog`, `crowdstrike-edr`, `windows-audit`. The API, the CLI and the console
manage a stream through it, and everything a stream needs hangs off it:
where records come in, whether they are transformed, the table they land in,
the detections that run against it.

Without it, onboarding a stream means editing four systems that share no
concept of "this is one source" -- receiver match rules, a transform's
input and output topics, loader table routing, and a table definition with no
link back to any of them -- and hoping the naming stays consistent.

## Two tiers, not two systems

**Global services** are infrastructure, configured once and shared by every
source. Their config says *how*: brokers, connection strings, TLS, buffer
sizes, scaling.

| Service | Role |
| --- | --- |
| receiver | HTTP/gRPC ingestion, match routing, `_source` injection |
| loader | landing records to ClickHouse, schema-aware insert |
| archiver | landing records to S3 or a file archive |

**Sources** say *what*. Each one holds its scoped components rather
than being listed inside a service's config:

The table lists the components of a source and whether each is required.

| Component | Required | Purpose |
| --- | --- | --- |
| identity | Yes | `_source` label, display name |
| origin | Yes | Where records come from |
| schema | Yes | ClickHouse table definition |
| transform | No | Enrichment or normalisation stage |
| flow | No | Transport and archive |
| views | No | Naming-standard views |

- origin: exactly one of a receiver `match` rule, a `fetcher`, or `external` for your own pipeline. See [external pipelines](external-pipelines.md).
- schema: starts as the common header alone. See [the schema system](schema.md).
- transform: a DFE transform app, or `engine: external` for your own.
- transform `programs`: the VRL or Vector files the version runs, at most 512 KiB together. They travel with an export. A write that leaves them out keeps them and `[]` clears them. A source stored by an earlier release has none set (`null`): its instance keeps the files written on it, and it can't be exported until one of them is saved through the app file endpoint. Changing them needs `helmvars:write`, and a deployed source takes a new version, which runs once that version is deployed. A protected variable locks edits, so a deploy ships the stored version without checking it again. A caller without `helmvars:read` sees `programs_withheld: true` in their place and can't export them.
- flow: `transport` (bus or direct) and `archive`. Unset takes the deployment default. See [source flow](source-flow.md).
- views: sigma, ecs, cim and ocsf, with per-source overrides.

A source-scoped component is logical config, not a deployment the operator
manages. One transform-vector deployment may run the transforms of twenty
sources. The source says *this source needs a vector transform with this
config*, and the deployment layer decides which instance runs it.

Detections are not a source component. A rule names its source (`source:` in its
file under `config/rules/`), and a hunt runs rules on a schedule
([source-detections.md](source-detections.md)).

| Source component | Runs on | How |
| --- | --- | --- |
| `source.match` | the receiver pool | compiled into a receiver `rules` row |
| `source.fetcher` | one fetcher instance per source | compiled into its overlay (see below) |
| `source.transform` | one transform instance per source | compiled into its overlay |
| `source.schema` | dfe-engine | DDL generated and applied by the engine |
| `source.views` | dfe-engine | naming-standard compatibility views |

The fetcher overlay holds the stanza and the org `fetcher.org` names.

## The `_source` label

`_source` is the single identifier that ties the four systems together. The
receiver stamps it into the JSON payload at ingest, and from there every other
name is derived rather than configured:

```text
_source = "filebeat"

Kafka topics:
  filebeat_land     raw records from the receiver
  filebeat_load     transformed records (only when a transform exists)

ClickHouse:
  Table: {db}.filebeat
  _source column value: "filebeat"
```

Because it is stamped before the record reaches the bus, the downstream stages
read it directly and carry no routing config.

The naming rules:

- A Kubernetes DNS-1123 label: it starts with a lowercase letter, ends with a lowercase letter or digit and holds only lowercase letters, digits and hyphens between (`_SOURCE_PATTERN` in `src/dfe_engine/source/models.py`)
- Hyphens, never underscores. A source-bound app deploys one instance named for
  the source, and that name becomes an Argo Application and a set of Kubernetes
  object names, so the charset has to be a subset of what a label allows.
- Max 40 characters, the cap the instance name carries. dfe-infra's layer2-apps
  ApplicationSet bounds the Helm release name of an Application past 53
  characters, so a 40-character name deploys on Kubernetes too.
- Unique across all sources

A hyphenated name has to be quoted in a ClickHouse identifier position, so the DDL generator backtick-quotes every identifier (`quote_ident` in `src/dfe_engine/schema/schema_ddl.py`).

Where to read next:

| Doc | Covers |
| --- | --- |
| [Source definition](source-definition.md) | The source YAML and what a write is validated against |
| [Source registry](source-registry.md) | States, storage backends, CRUD, deploy topics, the API |
| [Source flow](source-flow.md) | The two transports and how a change reaches a pod |
| [Source catalogue](source-catalogue.md) | The catalogue, the library seed and pinned content |
| [Source routing](source-routing.md) | The exact receiver and loader config it compiles into |
| [External pipelines](external-pipelines.md) | Your own Vector, Fluentd or Logstash as origin or transform |
| [Source detections](source-detections.md) | Rules, hunts and Sigma views |
