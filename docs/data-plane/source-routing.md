<!--
  Project:   dfe-engine
  File:      docs/data-plane/source-routing.md
  Purpose:   The exact receiver and loader config a source definition compiles into
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# What a source compiles into

The engine emits the receiver's and the loader's native config -- not a DFE
wrapper the services then translate. This is what to read when a deployed pod's
behaviour has to be traced back to a source definition. The flow
is [source-flow.md](source-flow.md). The fields are
[source-definition.md](source-definition.md).

## The receiver

The engine emits four receiver blocks, plus an `auth` block per bearer listener and the `wec` ones where a credential signs [Windows hosts](windows-hosts.md) in, each the exact serde the receiver deserialises (`src/config/mod.rs`, and scalo-rs `rules::RuleSetConfig` for `rules`):

1. Iterate ACTIVE sources -- dormant and disabled are excluded
2. Each source's `match` or `when` becomes one block of `rules` rows, and each bound compatibility profile one block per field it sets. Blocks run in the deployment's rule order, first match per field wins
3. A matching row sets `_source` in the JSON payload. Only a bound profile's rows set `_org_id`, otherwise a record's org is its ingest credential's binding, else `routing.default_org_id`
4. Topic = `source_to_topic[_source]` when overridden, else `{_source}{topic_suffix}`
5. An unmatched record gets `default_source`

```yaml
routing:
  default_source: main            # _source when no rule matches
  default_org_id: acme-prod       # _org_id an unbound sender's records take: your org's first tenant id
  topic_suffix: _land             # Topic derives as {_source}{topic_suffix}
  source_to_topic: {}             # Per-source topic overrides (rarely needed)
  source_org_id: disallow         # ingest.source_org_id: whether a sender's _org_id is kept
rules:
  targets: [_source, _org_id]     # The order the receiver sets them in
  rules:                          # Compiled from Source.match, first match wins
    - id: source.filebeat
      match: {field: tags.collector.type, op: equals, value: filebeat}
      set: {_source: {value: filebeat}}
ingest_bindings:                  # Compiled from the ingest credentials, as tenant ids
  credentials:
    acme-agents: {orgs: [acme-prod, acme-dev], default_org: acme-prod}
server:                           # Likewise grpc, otlp, splunk_hec and prometheus_rw
  auth:
    mode: bearer                  # none until a credential lists the listener
    bearer:
      secret_source: "aws:<DFE_ENGINE_SECRETS_NAME_PREFIX>/ingest/bearer-tokens/http"
      refresh_interval_secs: 60
```

| Source `match.operator` | Receiver row `op` |
| --- | --- |
| `equals` | `equals` |
| `not_equals` | `equals` with `negate: true` |
| `exists` | `exists` |
| `includes` | `contains` |
| `starts_with` | `starts_with` |
| `ends_with` | `ends_with` |
| `always` | no row (see below) |

`always` compiles to no row because `default_source` already sends an unmatched record there.

A match is one test, or `all` or `any` of several, nested up to four groups deep, and `negate` inverts the test or group it sits on. The receiver has `all` but no `any`, so the engine compiles a match to rows, any one of which matching labels the record:

| Source match | Receiver rows |
| --- | --- |
| a test | one row, `source.<name>` |
| `all: [a, b]` | one row, `match: {all: [a, b]}` |
| `any: [a, b]` | one row per branch, in declared order |
| `negate` on `all` | one row, `match: {all: [...], negate: true}` |
| `negate` on `any` | one row of the negated parts, by de Morgan's laws |
| `all: [a, any: [b, c]]` | `all: [a, b]` and `all: [a, c]` |

The `any` branch rows are named `source.<name>.1` and `.2`.

A match that compiles to more than 32 rows is refused at save. Move the `any` outward. A source may carry `when`, a [CEL](https://cel.dev/) ([spec](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md)) Fast condition, in place of `match`. It compiles to one row with that `when`, and the save checks it under the profile the receiver compiles with, so regex, iteration and time functions are refused with the span of the call. [Why DFE uses CEL](https://github.com/hyperi-io/dfe-infra/blob/main/docs/design-principles.md#cel-what-it-is-and-why-dfe-uses-it) says what it is.

Every save compiles the source's rows and checks them with scalo.rules as the receiver will. A refusal is a 422 `invalid_rule`, each problem with its field and, for `when`, its UTF-16 span in `rule_errors`. A stored block that no longer compiles is left out of the rule set with a loud warning rather than failing the whole receiver config, and `GET /api/v1/ingest/rules` lists it with `compiled: false`.

## Rule order and compatibility profiles

Blocks run in the order `governance/settings/ingest-order.yaml` stores, one list per field. A block the order does not name runs after every one it does, sources by name, then profiles by id. The receiver's `default` runs last for each field and does not move. `GET /api/v1/ingest/rules` lists every block in the order it runs, with each one's warnings, among them the rows an earlier row always shadows. `POST /api/v1/ingest/rules/order` takes one field's full list with that list's `If-Match`.

A pack's source runs before a generic one for the same log, so an install puts the pack's sources at the front of the `_source` list, and a remove takes them out ([packs.md](../control-plane/packs.md)).

The table gives each answer of the order route and when it comes.

| Answer | When |
| --- | --- |
| 200 | Stored, and the receiver rules recompiled |
| 409 `order_conflict` | The list names other blocks than the field has |
| 412 `etag_mismatch` | The order changed since it was read |
| 422 `invalid_order` | A block listed twice, or the pinned `default` |
| 428 | No `If-Match` |

- 200: `reload: hot` is the receiver taking the order where it stands.
- 409 `order_conflict`: the current list is in `blocks`.

A compatibility profile is versioned data in the dfe-schemas wheel, copied into the deploy repo's `config/compat-profiles/` at startup, never code. Its rows read another platform's header and set `_source`, `_org_id` or both. A source binds profiles with `compat_profiles`, else takes the deployment's list (`PUT /api/v1/ingest/compat`), and `[]` binds none.

- A row setting `_source` runs once for the deployment, with its `aliases` lookup filled from each bound source's `aliases.<profile>`, mapped to that source's label. A value no source aliases sets nothing.
- A row setting `_org_id` compiles once per bound source, guarded with `_source equals <label>`, so it reads that source's records and no others. The receiver sets `_source` first in the same pass.
- A row the profile lists under `opt_in` compiles just for a binding that names it.
- One version of a profile compiles per deployment. A save binding a second is refused.

`elastic-agent` routes on `data_stream.dataset`, Elastic's identifier per source. `dfe-legacy-2x` reads a DFE 2.0 or 2.1 sender's `tags.event.category` and `tags.event.org_id`.

## Ingest credentials and bearer listeners

`ingest_bindings` holds each ingest credential's orgs as the tenant ids they own, and its default as its default org's first tenant id. Every record's `_org_id` is held to the binding of the credential that sent it, and a bearer credential with no entry may land records under `default_org_id` alone. One with `wec` and no entry lands none. A credential naming an org that is no longer registered is left out for that reason.

Each bearer listener runs `mode: none` until it is closed, and every record it takes then lands under `default_org_id`. An operator closes it with `POST /api/v1/ingest/listeners/<listener>/close`, or by adding an ingest credential that lists it, and an org's admin adds one only once it is closed. From then it runs `mode: bearer`, reading the `<id>:<token>` lines the engine writes to `ingest/bearer-tokens/<listener>`. It stays that way after the last credential goes, until an operator calls `POST /api/v1/ingest/listeners/<listener>/open`. A request then gets 401 unless it presents the engine's own synthetic-data token on `http`. A write that would take a credential off a listener answers 503 while the closed list can't be stored in the deploy repo. The engine's own `dfe-engine-synthetic-data` closes no listener (see `docs/control-plane/synthetic-data.md`), and the closed ones are listed in the deploy repo's `governance/settings/ingest_listeners.yaml`.

- `secret_source` follows `DFE_ENGINE_SECRETS_PROVIDER`: `vault:<mount>/...:value` for openbao, `aws:<DFE_ENGINE_SECRETS_NAME_PREFIX>/...` for aws and `file:/var/run/secrets/dfe/ingest-bearer-tokens/<listener>` for file.
- For file, the deployment mounts that one directory read-only into the receiver. On Kubernetes that directory is the Secret `DFE_ENGINE_INGEST_BEARER_SECRET` names, which the engine writes one key per listener into.
- A credential on any other backend fails the compile, naming the setting to change.
- The receiver re-reads each listener's secret every 60 seconds (`refresh_interval_secs`). A deleted, disabled or rotated credential's token stops within about a minute, plus the kubelet's sync of a mounted Secret.

On the direct transport there is no topic between stages, so `destinations.sources` keys each source's landing label to a named endpoint -- the loader, because a source with a transform is refused on direct -- and every name it uses is listed beside it as `<name>: {grpc: {endpoint: <uri>}}`. The key is the `_source` the row set, so the one rule evaluation that labels a record also picks where it goes.

### A remote site's credential

A credential with `relay` lists the orgs a site may write to, the sources it may write in each, and the other sites whose records it passes on:

```json
{"relay": {"writes": [{"org": "acme", "sources": ["dns"]}], "forwards": ["site-south"]}}
```

It compiles to one `writes` entry for each tenant id of the org:

```yaml
ingest_bindings:
  credentials:
    site-north:
      relay:
        writes:
          - {org: acme-prod, sources: [dns]}
          - {org: acme-dev, sources: [dns]}
        forwards: [site-south]
```

- While the deployed dfe-receiver's config schema has no `relay` key, a create or change answers `409 relay_unsupported`. Any stored one leaves the bindings with its token, and the engine logs a warning. One that is mounted and can't be read does the same to the stored ones, and a create or change answers `500 contract_unreadable`. With no config contract mounted the engine can't tell, so it checks nothing. A contract that changes on disk is read again at the next use, with no restart.
- `rotate?keep_previous=true` leaves the old token working beside the new one, so a site can change over with no gap. `DELETE .../previous-token?previous_token_id=<id>` ends the old one it names, as does a rotate without it.
- Only a caller whose grant covers every org sees or writes one. It takes the `http` listener, `otlp` or both, `http` alone where it names none, and any other answers `422 invalid_binding`. On `otlp` a site sends to either OTLP port, which needs `otlp.enabled` on. With that off, the receiver won't start with a site unless `http` reads tokens, and the engine doesn't check for it. Every other read of the receiver's config leaves its binding out for anyone else, and dfe-fetcher's leaves out `signed_files.sites`.
- Writing dfe-fetcher's `signed_files.sites`, or moving a `deploy.service` to or from dfe-fetcher, takes `org:read` over every org. The commit, review and audit entry for a config write of `signed_files.sites` name its path as `config`. Undeploying dfe-fetcher takes `deployment:delete` alone, and its sites go with its config. A source save that `signed_files` stops from sharing the one dfe-fetcher answers that the engine log has the reason.
- A source has to exist, belong to every org or to the one it is listed under, and land its records under its own name.
- A forward names another site's credential, and no chain of forwards may lead back to where it started.
- An org can't be deleted while another org's site writes to it (`409 org_bound`). A disabled org leaves the bindings' `writes`. A site with nothing left to write or forward, or that names an org whose file doesn't load, leaves the bindings and loses its token.
- A source a site writes can't be deleted, renamed, moved to another org or given another landing label (`409 source_bound`, or `422 invalid_document` from an action), so take it out of the credential's `writes` first. A change merged by hand in the deploy repo isn't checked.

#### Settings that keep a site's records safe

A site deletes its copy of a record once the receiver confirms it. Beside the first site's binding, a sync sets the receiver's `server.acknowledgements.enabled`, `otlp.acknowledgements.enabled` and `routing.dlq.file_durable` to `true`, whichever listeners the site uses. It leaves one the base config or the overlay already sets. Each stays set after the last `relay` credential goes.

These settings are checked while a `relay` credential exists.

| App | Setting | Has to be |
|---|---|---|
| dfe-receiver | `server.acknowledgements.enabled` and `otlp.acknowledgements.enabled` | `true` |
| dfe-receiver | `kafka.librdkafka_overrides`, `acks` or `request.required.acks` | `all` or `-1`, where there is a Kafka broker |
| dfe-receiver | `routing.dlq.enabled`, `file_enabled` and `file_durable` | `true` |
| dfe-receiver | `routing.dlq.mode` | anything but `kafka_only` |
| dfe-receiver | `routing.dlq.file_max_bytes` | at least 1232896, or 0 where no dead letter goes to Kafka |
| dfe-loader | `routing.dlq.enabled` | `true` |
| dfe-loader | `routing.dlq.mode` | anything but `disabled` |
| dfe-loader | the rest of `routing.dlq` | a file or a Kafka topic left to take dead letters |
| dfe-loader | `kafka.acknowledgements.enabled`, or `grpc.acknowledgements.enabled` where `transport` is `grpc` | `true` |
| each transform | `source.acknowledgements.enabled` | `true` |

- On Kubernetes, creating a `relay` credential or adding a listener to one answers `409 relay_delivery_unsafe` until the Argo CD cluster Secret has the annotation `dfe.hyperi.io/relay: "true"`. The charts then give dfe-receiver and dfe-loader the volume and dead letter settings a site needs, and set `DFE_ENGINE_INGEST_RELAY_READY`.
- Creating a `relay` credential answers `409 relay_delivery_unsafe` while a deployed app breaks one, and the `detail` names each setting to change. So does adding a listener to one. No other change to a credential is checked.
- An overlay write is refused the same way only where it adds a fault. One that leaves an old fault standing or mends it still lands. Taking a site's binding out while a sync would write it back is a new fault, but undeploying dfe-receiver isn't.
- An overlay write treats an org or credential file that can't be read as a `relay` credential. A new credential, or one that gains a listener, is rejected when the deploy remote doesn't answer, or when an overlay or contract can't be read.
- A write that adds or changes an override of the receiver's bindings, under `configOverrides` or any `extraEnv` name the receiver reads, is refused with or without a `relay` credential. A sync removes a stored one.
- `dfe local revert` isn't checked, because it's the break-glass command. A fault merged by hand still lands, and the engine logs an error naming each setting at its next pass over the deploy repo.
- An overlay write whose check passed just before another engine replica stored the first `relay` credential can still land, and the same pass logs it.
- A sync that adds the first site's binding is refused while dfe-receiver, dfe-loader or a transform has a fault, or while an overlay, contract or base config of the last two can't be read. Mend it, then sync again. The sync goes on with every other app, and a caller below system scope isn't told why.
- On Compose each transform overlay is checked, as each has its own container. Any other app is checked on the one it renders from, the first by name, and a delete on what it leaves running. A receiver base config the engine can't read stops a create or an added listener, but not a sync.
- `extraEnv` counts where it reaches the app, and `configOverrides` counts on Kubernetes alone. An `extraEnv` value that holds a whole section, such as `DFE_RECEIVER_ROUTING__DLQ`, is refused by name, so set each key by a name of its own. On Compose a checked value that holds `$` or `#` is rejected too.
- The engine can't see an environment variable set outside it, such as the `DFE_RECEIVER_DLQ_MODE` and `DFE_LOADER_DLQ_MODE` a Helm chart sets. Either beats the same key under `config`. Only the receiver checks whether a destination confirms delivery.
- `dfe local` checks its writes only where the engine's `orgs` directory is on the same host. `dfe local revert` skips the check.

## The loader

The loader takes the target table from the first `table_fields` hit, and its
default is `_source` -- the field the receiver just stamped. The two halves meet
with no lookup at all:

1. The loader reads `_source` from the payload
2. `_source` is the target table: `{default_db}.{_source}`
3. `source_to_table` maps every active and dormant source to its table. A dormant source's rows still arrive through a parent source's transform, and a loader sent `table_schema_versions`, empty or not, routes only to the tables these blocks list, sending anything else to `main`
4. The table's columns come from ClickHouse `system.columns`, which the engine created from the source definition ([schema-sync.md](schema-sync.md))
5. `table_schema_versions` maps each deployed source's table to `<deployed version>+<meta-schema version>+<derived-schema version>`, so a deploy that adds columns changes the block and the loader re-reads that table. The last two parts are the versions the table was built from: the source's pin, else the schema's `current`, so a new version changes the string for a source that pins none. A part is left out when the source has no such schema
6. The block holds table names and versions, never columns. It is rendered into one ConfigMap, which Kubernetes caps at 1 MiB

```yaml
# The compiled loader block (dfe-loader RoutingConfig):
routing:
  default_db: dfe                 # Database (or per-org via org_routes)
  default_org_id: acme-prod       # Tenant for a record with no _org_id
  source_to_table: {}             # Every active and dormant source: its table
  table_schema_versions: {}       # Each deployed source's table: <deployed version>+<meta version>+<derived version>
```

A fetched source's fetcher is compiled with `org_id`, the first tenant id of the org its `fetcher.org` names (`default_org_id` when unset), and `default_org_id`.

`default_org_id` is the same in every app: your org's first tenant id, your org being the one `PUT /api/v1/system/organisation` names, so a hunt for your org reads every record that names no org. Naming your org, or changing its org IDs, recompiles the apps. With no org named as yours, or one that is not registered and enabled, it is `unassigned`, which no org may hold as a name or an org ID, so only a caller reading every org reads those records. With gitops off the engine writes no app overlay, so the apps keep their built-in `default`.

Every key the engine emits must exist in dfe-loader's `RoutingConfig`
(`src/config/pipeline.rs`): serde drops an unknown key without complaint, so an
invented one would silently leave the loader on its default. The engine
model is pinned to that struct by a test that reads the Rust source.
