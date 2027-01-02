<!--
  Project:   dfe-engine
  File:      docs/data-plane/source-registry.md
  Purpose:   Source states, where the definitions are stored, CRUD, and the API surface
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Storing and operating a source

Where a source definition lives, what its state means for the table and the
deployed apps, and the surface that changes it. The file itself is
[source-definition.md](source-definition.md).

## States

A source has a tri-state lifecycle, not a boolean toggle:

The table gives what each state does to the table, the routing and the receiver match.

| State | Schema (table) | Routing and transform | Receiver match |
| --- | --- | --- | --- |
| `active` | materialised | on | held |
| `dormant` | retained | off | held |
| `disabled` | retained | off | released |

- `active`: the table is materialised by an idempotent CREATE. The match is held and conflict-checked.
- `dormant`: the table is retained, pre-positioned and never dropped. The match is held and conflict-checked, because the source may activate later.
- `disabled`: the table is retained and nothing drops it. Drop it by hand if the data is not wanted. The match is released so another source may claim it.

A source moves freely between active, dormant and disabled, and its table stays in every state.

```mermaid
---
config:
  theme: base
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    actorBkg: "#FFFFFF"
    actorBorder: "#94A3B8"
    actorTextColor: "#0F172A"
    actorLineColor: "#64748B"
    signalColor: "#64748B"
    signalTextColor: "#0F172A"
    noteBkgColor: "#FFFFFF"
    noteBorderColor: "#94A3B8"
    noteTextColor: "#0F172A"
  themeCSS: >-
    .messageText{paint-order:stroke;stroke:#FFFFFF;stroke-width:3px;stroke-linejoin:round}
---
stateDiagram-v2
    direction LR
    accTitle: L4 Detail -- Source lifecycle through active
    accDescr: A source is created active. It moves between active and dormant, and between active and disabled, and its table stays in every state.
    [*] --> Active: create
    Active --> Dormant: pause
    Dormant --> Active: resume
    Active --> Disabled: turn off
    Disabled --> Active: re-enable
```

*Figure 1. L4 Detail -- Source lifecycle through active. Each move is a `PATCH /api/v1/sources/{name}` naming the target `state`.* Up: [Data plane](README.md).

```mermaid
---
config:
  theme: base
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    actorBkg: "#FFFFFF"
    actorBorder: "#94A3B8"
    actorTextColor: "#0F172A"
    actorLineColor: "#64748B"
    signalColor: "#64748B"
    signalTextColor: "#0F172A"
    noteBkgColor: "#FFFFFF"
    noteBorderColor: "#94A3B8"
    noteTextColor: "#0F172A"
  themeCSS: >-
    .messageText{paint-order:stroke;stroke:#FFFFFF;stroke-width:3px;stroke-linejoin:round}
---
stateDiagram-v2
    direction LR
    accTitle: L4 Detail -- Source lifecycle between dormant and disabled
    accDescr: A source moves directly between dormant and disabled in either direction, and its table stays in both states.
    Dormant --> Disabled: turn off
    Disabled --> Dormant: pause
```

*Figure 2. L4 Detail -- Source lifecycle between dormant and disabled. Each move is a `PATCH /api/v1/sources/{name}` naming the target `state`.* Up: [Data plane](README.md).

Materialisation derives from the declared state alone: CREATE on active, and
no DDL on dormant or disabled. Creates are idempotent, and nothing drops a
source's table.

The deployed apps follow the same declaration. Every source write ends by
reconciling the deploy repo: the receiver's rules and the loader's table map
are recompiled from the active sources, and a fetcher-based source has a
fetcher instance named for it while it is active and deployed, and none
otherwise. The write reports what it changed (`apps_synced`). A failed
reconcile never fails the write, and `POST /api/v1/sources/reconcile-apps`
retries it.

`enabled` remains as a compat accessor: `enabled == (state == active)`. It is
serialised on API responses, and writes accept either field -- `state` wins
when both are sent, `enabled: true` maps to `active`, `enabled: false` to
`disabled`. A PUT that omits both keeps the existing state, so editing a
description never silently re-activates a dormant source. `PATCH
/api/v1/sources/{name}` changes the state without creating a new version.

## Where the definitions live

One YAML file per source, managed by `SourceRegistry` over two backends:

- gitcrud, used whenever gitops is enabled: the all-in-one
  source YAML IS the gitcrud doc in the deploy repo's `config/sources/`
  (ResourceClass `sources`). Every mutation is one git commit attributed to the
  caller, and the stored doc carries the universal gitcrud `metadata` block.
- DirectoryConfigStore, the standalone fallback: a plain YAML directory as
  SSoT -- the same cached, callback-driven store `ServiceConfigRegistry` uses. It
  never commits: governed writes go through gitcrud.

```text
# gitcrud backend                   # DirectoryConfigStore backend
<deploy_repo>/                      <config_directory>/
  config/                             sources/
    sources/                            filebeat.yaml
      filebeat.yaml                     syslog.yaml
      syslog.yaml                       ...
```

## Operations

The table gives what each operation does.

| Operation | Effect |
| --- | --- |
| Create | Validates, updates match rules |
| Create from catalogue | The ordinary create, from a catalogue entry |
| Deploy | Runs the schema DDL, then creates topics |
| Read | Definition plus status overlay |
| Update | Validates, migrates the schema, recompiles |
| Delete | Removes the definition, and its topics unless a review held it |
| List | All sources with status overlay |

- Create: validates the definition and updates receiver match rules. No topics, no DDL, because those land on deploy.
- Create from catalogue: reads one file of the dfe-schemas `catalogue/` tree the engine installs, which is the write body for the entry. It swaps in the match rule the chosen intake derives and the variant the caller picks, then takes the ordinary create path. An entry whose transform variant the deployed contract doesn't list is rejected as `missing_variant` in `failed`. The request answers 409 only when every entry is rejected as a conflict or a missing variant ([source catalogue](source-catalogue.md)).
- Deploy: runs the schema DDL, then creates that source's Kafka topics for the version being deployed.
- Read: the definition plus a status overlay (topic exists, table exists, transform running).
- Update: validates, migrates the schema if fields changed and recompiles receiver and transform config.
- Delete: removes the definition (one attributed git commit on the gitcrud backend) and the topics its deploys created. Events still on those topics, sent but not loaded yet, are lost. A delete held for review keeps the topics when it merges, and so does removing a pack. The table and its rows are preserved. The all-sources dashboards (DFE Throughput) stop counting them when the source had its own table, and still count its rows in a shared one. To pause instead, set `state: dormant` or `disabled`.
- List: all sources with the status overlay (healthy, degraded, disabled).

## Topics on deploy and delete

**Topics are created on deploy.** DFE creates `<source>_land` (unless the source lands on the shared topic, which the landing source owns) and `<source>_load` when that version has a transform. It does not leave them to the broker's `auto.create.topics.enable`, which yields mis-partitioned unmanaged topics and on Confluent Cloud non-Dedicated is not available at all.

- A source on the bus transport fails its deploy when a topic is not created. The call answers 502 `topics_not_created`, naming each topic and the broker's error code and the source is not marked deployed, because its receiver would answer 503 for every record. The table is already in place, so the next deploy re-runs both steps.
- With tenant isolation on, a source's deploy puts its table's access rules in place first and finishes only once they are. Where ClickHouse doesn't take them the call answers 502 `access_rules_not_applied` and no topic or app is made. The version's deploy record gives the reason in `refused`. Deploy the source again to retry. A deploy from a merged review is also retried by the next pass over merged deploys. With isolation on or off, a deploy is rejected the same way while `tenant.setting` is renamed and users are still pinned to the former name.
- Off the bus a topic that could not be created comes back in `topics_failed` and the deploy goes ahead.
- Width comes from `DFE_ENGINE_KAFKA_TOPIC_PARTITIONS` and `DFE_ENGINE_KAFKA_TOPIC_REPLICATION_FACTOR` and the message size from `DFE_ENGINE_KAFKA_TOPIC_MAX_MESSAGE_BYTES`, the same size the bootstrap topics carry.
- A brokerless profile (`DFE_ENGINE_TRANSPORT_BUS_PRESENT=false`) skips it, since reaching for a broker that is not there costs every deploy the admin timeout.
- `DFE_ENGINE_KAFKA_ENSURE_TOPICS=false` turns it off where a broker does exist.

**And removed on delete.** The same dial governs both ends: a deployment whose
engine creates a source's topics also deletes that pair when the source is
deleted, because a topic nothing can write to still costs a partition assignment
in every loader. Deleting a topic destroys what is on it, so the removal is in
the audit record. Turn `DFE_ENGINE_KAFKA_ENSURE_TOPICS` off to keep the topics and reap
them yourself.

## The API surface

Sources are the primary API entity (see
[ui-api-guide.md](../control-plane/ui-api-guide.md)):

```text
GET    /api/v1/sources                  # List sources (paginated)
POST   /api/v1/sources                  # Create source (flat write body; views/transform/fetcher inline)
GET    /api/v1/sources/catalogue        # Sources DFE ships ready to create, each saying whether the deployed transform ships its variant, omitting entries already stored unless include_stored is set (filter: intake, search, tags, engine)
GET    /api/v1/sources/catalogue-tags   # Directories under catalogue/ (id, display name, description), plus untagged for files in the catalogue root (filter: name prefix)
POST   /api/v1/sources/from-catalogue   # Create sources from catalogue entries, at most 50 in one request
GET    /api/v1/sources/reserved-names   # Table names the core schema owns, which a source may not take (a save named for one is a 409 conflict)
GET    /api/v1/sources/{name}           # Get source (deployed-version accessors + state + enabled)
GET    /api/v1/sources/{name}/versions/{version}  # One immutable version snapshot
GET    /api/v1/sources/{name}/columns   # Composed schema columns for a version
POST   /api/v1/sources/{name}/build     # Build DDL from a source version
POST   /api/v1/sources/{name}/plan      # Dry-run deploy plan (not persisted)
POST   /api/v1/sources/{name}/deploy    # Apply plan DDL to ClickHouse, create the topics, set deployed_version (502 when a bus source's topics are not created)
PUT    /api/v1/sources/{name}           # Update source (bumps major version when a deployed pin changes)
PATCH  /api/v1/sources/{name}           # Set lifecycle state (state or enabled) - no new version
DELETE /api/v1/sources/{name}           # Delete the definition (200 with the reconcile's apps_synced and restart_required)
POST   /api/v1/sources/bulk             # Bulk action: enable | disable | dormant | delete | deploy
POST   /api/v1/sources/seed             # Seed built-in sources (non-destructive)
```

The rest of the source routes (flow, lag, signals, sample, export and import, the
engine list, `reconcile-apps`) are in the OpenAPI spec, `openapi/openapi.json`.

Transform, fetcher and views are sections of the source write body, not
sub-resources. The global service configs (receiver, loader, archiver) live
under the service-config API and hold infrastructure settings and nothing else -- their
per-source routing is compiled, and a hand edit to it is drift. Adding a data
source is one POST. The engine handles the topics, the DDL and the wiring.
