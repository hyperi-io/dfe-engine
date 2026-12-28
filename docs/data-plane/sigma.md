<!--
  Project:      dfe-engine
  File:         docs/data-plane/sigma.md
  Purpose:      Sigma rule-provider pipeline - feeds, catalogue, propagation, views
  Language:     Markdown
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# Sigma detection pipeline

Sigma is a beta, held back until it is tested from feed to detection. It is off by default behind `sigma.enabled` (`DFE_ENGINE_SIGMA_ENABLED=true`), and while it is off every path under `/api/v1/sigma` answers 404. The work to finish it is tracked in <https://github.com/hyperi-io/dfe-engine/issues/887>.

What works today is the source mapping. A `sigma` entry in a source's `views` is a field-map view, and it deploys whether the flag is on or off. The console does not offer Sigma for a new view, and an existing view keeps it. The rest of the pipeline sits behind the flag, works through the API only with no console flow, and has not yet run from feed to detection.

The design turns community and commercial Sigma rules into DFE detections. External
feeds are pulled into an operator-curated catalogue. The operator SELECTS the
rules they want. Propagation then generates a DFE detection rule for each selected rule and each
source it matches and binds each rule into that source's one hunt, running
against the source's own table. Everything is stored in the deploy repo via gitcrud, so
every change is one attributed commit (survivable + audited).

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
  accTitle: L4 Detail -- Sigma collection and selection
  accDescr: Providers pull rules from SigmaHQ git, a local directory and the Valhalla API, normalise them and upsert them into the catalogue. The operator selects rules from the catalogue.

  subgraph COLLECT["Collect"]
    GIT[("<b>SigmaHQ git</b>")]
    LOCAL[("<b>local dir</b>")]
    VAL[("<b>Valhalla API</b>")]
    P["<b>providers</b>"]
  end
  CAT[("<b>catalogue</b><br/><span>id-keyed gitcrud</span>")]
  SEL["<b>selection</b>"]
  GIT --> P
  LOCAL --> P
  VAL --> P
  P -->|normalise + upsert| CAT
  CAT -->|operator selects| SEL
  class GIT,VAL ext
  class LOCAL,CAT store
  class P,SEL part
  %% merrow:begin
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style COLLECT fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  %% merrow:end
```

*Figure 1. L4 Detail -- Sigma collection and selection. The SigmaHQ git and Valhalla API boxes are outside DFE.* Up: [Data plane](README.md).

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
  accTitle: L4 Detail -- Sigma propagation and run
  accDescr: Propagation generates a DFE rule for each selected rule and each source it matches, and binds the rule into that source's one Sigma hunt. The hunt runner runs it against the source's table.

  SEL["<b>selection</b>"]
  RULES["<b>DFE rules + hunts</b>"]
  subgraph RUN["Run"]
    HR["<b>hunt runner</b>"]
    SRC[("<b>source table</b>")]
  end
  SEL -->|propagate| RULES
  RULES --> HR
  HR --> SRC
  class SRC store
  class SEL,RULES,HR part
  %% merrow:begin
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style RUN fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  %% merrow:end
```

*Figure 2. L4 Detail -- Sigma propagation and run.* Up: [Data plane](README.md).

## Providers - pull external feeds

A provider fetches Sigma rules from an external feed and normalises each via
pySigma into a `SigmaRuleDoc` (a mandatory UUID `id` plus `modified`/`date` change
signals, tagged with a provenance `origin`). Three kinds are built, and each works through the API with `sigma.enabled` on. The console has no page for providers or their sync status yet.

| Kind | Source | Auth |
| --- | --- | --- |
| `git_repo` | any git repo of `*.yml`, cloned via dulwich | git token via the scalo.secrets |
| `local_files` | a directory of `*.yml/*.yaml` under the config dir | - |
| `valhalla` | the Nextron Valhalla JSON feed | api key via the secrets store |

The default `git_repo` is `github.com/SigmaHQ/sigma`.

A provider config holds only a secret PATH, never a value. Reach is confined at
register time (`_validate_provider_reach`): a `local_files` directory must resolve
under the config dir. A `git_repo` url / `valhalla` base_url must be http(s), must
not target a loopback/link-local host (the `169.254.169.254` metadata endpoint is
link-local), and - when `DFE_ENGINE_SIGMA_ALLOWED_HOSTS` is set - must be allow-listed.
A `git_repo` subdir must be a relative path with no `..` (422 `path_escape`), and a
sync reads no file outside the clone and follows no symlink.

## Catalogue + selection

`sync_provider` fetches a provider and UPSERTs its docs by `id` into the id-keyed
gitcrud catalogue (`catalog.py`). The upsert is idempotent and local-edit
preserving: an operator can edit a catalogued rule and a later re-sync keeps that
edit (via `deep_merge`, where the operator's lists replace upstream's), reporting drift when the upstream
changed. The operator then SELECTS the rules to activate. Selection is its own
gitcrud object.

Writing a new rule is not built. `PUT /api/v1/sigma/catalogue/{rule_id}` edits a rule already in the catalogue and answers 404 for a new id, and the console has no catalogue browser or rule editor.

## Propagation - selection to live detections

`SigmaPropagator.propagate()` walks the selection and, for each selected rule,
generates a DFE detection `Rule` (the Sigma detection converted to a ClickHouse
WHERE over the source's table) plus a per-source hunt. The
generated rule carries a `sigma_rule_id` back-reference and a `sigma_provenance`
marker (the upstream change signal + a hash of the generated WHERE) so drift and
hand-edits are detected. Deselecting a rule leaves its binding STALE until pruned.
`bound_condition` holds the WHERE as data, each test with the column it reads, and
the hunt runner runs [many rules in one statement](../deployment/hunt-runner-reliability.md#sigma-rules-run-in-batches)
from it until someone edits it or the WHERE. `origin` holds the rule's author and tags, which each detection carries
as `rule_author` and `rule_tags`, and an edit through the API keeps both.

Propagation runs through the API only. There is no console flow for it.

pySigma parses the rule, and `condition.py` takes each test while its value is still typed. `plain_sql.py` writes the ClickHouse condition. Each test is true or false on every event, never NULL.

- A test for an empty value (`field: ''`) also matches an event without the field, because ingest may drop an empty value. Where the source has no such field at all, the test matches nothing. Under `not` it matches only an event that holds a value.
- Text matches whatever its case, as Sigma says, unless the rule uses `|cased`. `|re` keeps the pattern's own case rules.
- A column of any type is compared as text, so `EventID: 4688` finds a number or a string. `|gt` and `|lt` read the text as a number, and one that isn't a number matches nothing.
- A list column passes a test when any one of its values does.
- A list inside `_json` is compared as one text, `['a','b']`. `|contains` finds a value in it, unless the value holds a backslash or a quote, which that text escapes. A whole-value test doesn't find one.
- `|cidr` finds an IPv4 address in an IPv4, IPv6 or text column.

A field the source doesn't have reads as absent, and the binding lists it in `missing_fields`, as it does a field of a log source alternative left out for it. A `_json` path is never listed, because only an event can say whether it's there. These go in the report as `failed`, with the source:

- A rule that matches nothing, or everything, once its missing fields are gone.
- A rule that would match more without a field, such as one it leaves events out by (`selection and not filter`).
- A rule with a longer condition than a hunt can run.
- A source with no table of its own, because it names no schema or its events land in a shared table.
- A rule whose product the source's naming standard has no renaming for.
- A correlation rule, which is a whole query and not a condition.
- A keyword rule (`- needle`), because no column holds the whole event as text.
- A rule whose log source the source can't tell apart. The error ends with the rule's `definition` where it has one, such as an audit setting it needs.

A rule goes to the sources whose `sigma` view names its product. A rule with no product goes to the sources that declare its category or service, or have their own entry for it. A rule no source takes is listed in `skipped_no_source` with its log source.

A binding the run didn't bind, such as one whose rule now fails, keeps running as it was. The report lists it in `stale_bindings` with the reason, and deleting it stops it.

## Which events a log source means

A rule's `logsource` names a `category`, a `service` or both. The standard's default field map says which events each one means (`log_sources`), and propagation ANDs that test into the rule. A source's `sigma` view adds or replaces entries:

```yaml
views:
  - standard: sigma
    taxonomy: windows
    log_sources:
      - category: process_creation
        where:
          - {winlog.channel: Microsoft-Windows-Sysmon/Operational, event.code: 1}
```

`where` lists alternatives, each a map of field to a value or a list of values, in the naming standard's field names. An empty `where` takes every event. A view that declares its own `category` or `service` is an entry with no test for it.

The source's entries win for every facet they cover. A rule naming both takes the source's entry for the pair, else each facet from the source where it has one and from the standard where it doesn't, else the standard's pair, else its two single entries.

A rule is rejected when there is no entry, or when the source lacks a field in every alternative of one. A field that resolves only to a path inside `_json` counts as there, because only an event can say. A log source test the pySigma mapping adds is left out, because the entries replace it. The `ecs` and `sigma` maps list entries and `cim` lists none.

## Which field a rule reads

A source follows one naming standard: `rule_standard` on its `sigma` view, else the deployment's `fieldmap.default_standard`, which ships as `ecs`. The standard's default field map says how a rule's fields are renamed to it, by the rule's product ([dfe-schemas registries](https://github.com/hyperi-io/dfe-schemas/blob/main/docs/registries.md)). Another standard is a change of data, not of code.

Where an event holds other words than the rule writes, the field map says which. Sysmon's `Initiated: 'true'` is read as `egress`, and a rule testing a value the map has no word for is rejected. This applies only where the field is read where the standard's map puts it, so a field kept elsewhere, or one nothing maps, is read as the rule writes it.

A map also lists what its events never hold, such as a `DWORD` in `Details` under `ecs`. A rule looking for it, or testing that field with a regex, is rejected unless the source keeps the field elsewhere.

The first of these that has the renamed field is read:

1. What the source maps itself somewhere the standard's map doesn't put the field, which is not renamed at all: its `sigma` view's `custom_mappings`, then its own `sigma` field map, then the operator's `sigma/_default` map. That last one applies to every source, whatever its standard.
2. The column or `_json` path the standard's field map gives.
3. A column of that name, or of that name with its dots as underscores (`process_command_line`).
4. The same path inside `_json`.

A log source test reads its fields the same way, through the source's mapping of the Sigma name or the standard's.

A source that keeps the product's own names, such as raw CloudTrail, takes `rule_standard: sigma`. Its rules read the fields as they are written.

## Source views - Sigma-aligned columns

A person can query a source by Sigma's names (`Image`, `EventID`). Hunts don't read this view.
A source's `sigma` entry in `views` is the view definition: its `custom_mappings`
sit over the Sigma field maps, and each field reads a column or a path inside
`_json`. The deploy creates `{source}_sigma`, as for any naming standard, and
[field-mapping.md](field-mapping.md) has the rules.

dfe-schemas ships a default Sigma map, `registries/field-maps/sigma/_default.yaml`. It maps the Sigma names of Windows, macOS, Zeek and Kubernetes events to ECS columns, from the pySigma ECS pipelines. A field with an ECS column that depends on the rule's logsource (`CommandLine`, `User`, `OriginalFileName`) has no default there, so a source maps it.

## API + RBAC

The `/api/v1/sigma` router exposes provider CRUD + sync, catalogue browse/edit/
adopt, selection, field mappings, and propagate + bindings.
Reads need `sigma:read`, mutations `sigma:write`, and the URL/path-accepting
provider register/update/delete need `sigma:admin` (admin-only via the `*`
wildcard - the SSRF/path-reach surface). See [the permission taxonomy](../control-plane/rbac-roles.md#23-permission-taxonomy).

## Query cost attribution + the cost leaderboard

This section and the next are not part of Sigma, and they work with `sigma.enabled` off.

Every ClickHouse query the engine issues carries a JSON `DfeQueryTags` `log_comment`
(service / feature / tenant / kind / id), stamped by the `ClickHouseClientWrapper`
from a request-scoped `tags_context` (feature = the API route) or, for a hunt run,
directly by the worker (feature=hunts, id=the hunt). A materialised view over
`system.query_log` (`src/dfe_engine/clickhouse/query_log_archive.py`) lifts the tagged rows into
`<data database>.query_log_archive`, exploding the JSON into typed columns. dfe-schemas declares the table as optional. `GET
/api/v1/queries/cost-leaderboard` ranks the heaviest cost consumers (query count,
read rows/bytes, duration, peak memory) grouped by the attribution id - the
hunt-cost leaderboard for `feature=hunts`.

## Operator overview dashboards

Six views (`dfe_v_overview_*.sql` in dfe-schemas `views/`) give an at-a-glance
operator picture: active sources, ingest volume by source, pipeline lag (p95),
detections over time, hunt-fleet health, and storage growth. The engine applies
them with the dfe-schemas manifest.
