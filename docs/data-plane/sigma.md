<!--
  Project:      dfe-engine
  File:         docs/data-plane/sigma.md
  Purpose:      Rule feeds and rule groups, with Sigma as the shipped feed type
  Language:     Markdown
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# Rule feeds and rule groups

A feed brings in rules from outside the deployment, and a group says which of them run for which orgs. The engine fetches each feed, writes the rules this deployment's sources can answer, and tries each on past events without alerting. Quiet rules are turned on, and noisy ones wait for a person.

One feed type ships, `sigma`. A default install has no feeds, groups or generated rules. The work runs through the API and the `dfe` CLI, and the console has no page for it.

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
  accTitle: L4 Detail -- from a rule feed to a running hunt
  accDescr: A fetch writes a feed's files into the catalogue. The pass reads the catalogue with the groups and choices and writes the rules and one hunt a source, which the hunt runner runs.

  UP[("<b>feed source</b>")]
  CAT[("<b>catalogue</b>")]
  OUT[("<b>rules and hunts</b>")]
  HR["<b>hunt runner</b>"]
  UP -->|fetch| CAT
  CAT -->|pass| OUT
  OUT --> HR
  class UP ext
  class CAT,OUT store
  class HR part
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
  %% merrow:end
```

*Figure 1. L4 Detail -- from a rule feed to a running hunt.* Up: [Data plane](README.md).

## The files

Everything is a file in the deploy repo. People and packs write the inputs, which are reviewed like any other file where the deployment reviews writes.

| File | Holds | Written by |
|---|---|---|
| `config/feeds/<name>.yaml` | `type`, `from` (`git`, `files`, `valhalla`), `location`, `branch`, `subdir`, `secret_path`, `every`, `enabled`, `trial` | a person or a pack |
| `config/rule_groups/<name>.yaml` | `feed`, `match`, `include`, `exclude`, `orgs` | a person or a pack |
| `config/rule_choices/<feed>/<id>.yaml` | where a person overrules the engine | a person |
| `config/catalogue/<feed>/<id>.yaml` | one item as fetched | the fetch |
| `config/rules/<source>_<id>_<hash>.yaml` | one generated rule | the pass |
| `config/hunts/feeds_<source>.yaml` | the source's generated hunt | the pass |

The pass writes rules and hunts to main, also where writes are reviewed, because it works them out from what a merged review changed.

A file of these whose name holds more than ASCII letters, digits, `.`, `_` and `-` is skipped, and the list pages name it in `unreachable`. `GET /api/v1/feeds` also names a catalogue review branch whose name isn't UTF-8.

## Set one up

A feed that reads SigmaHQ's rules daily:

```http
PUT /api/v1/feeds/sigmahq
If-None-Match: *

{"type": "sigma", "from": "git", "location": "https://github.com/SigmaHQ/sigma", "branch": "master", "subdir": "rules"}
```

A group that runs its high and critical Windows rules for two orgs:

```http
PUT /api/v1/rule-groups/windows
If-None-Match: *

{"feed": "sigmahq", "match": {"product": ["windows"], "level": ["high", "critical"]}, "orgs": ["acme", "beta"]}
```

`POST /api/v1/rule-groups/preview` lists the items a group asks for and writes nothing. `POST /api/v1/feeds/sigmahq/sync` fetches a feed before it is due.

Where writes are reviewed, merge the feed's pull request before you write a group that names it. Until then the group gets 422 `unknown_feed`.

`match` names labels and the values that will do. A Sigma item has `product`, `category`, `service`, `level` and `status`. An empty `match` takes every item, and none takes only what `include` names.

A `files` feed reads a directory under the engine's config directory. A `git` or `valhalla` location is http or https, never a loopback or link-local host, and in `feeds.allowed_hosts` where that is set. A token or API key is named by `secret_path`, under `feeds/` in the secret store. A location holds no user or password. A redirect is followed to the same host and port, or from http to https on their default ports.

`every` is how often a feed is fetched, which is at least every 366 days.

## The fetch

A fetch reads the whole feed or nothing, and commits the difference from the catalogue as one change.

- Where writes are reviewed, that change is one pull request. While it is open, the next fetch waits and the feed shows its branch. Closing the pull request turns down that change alone, and a fetch that differs opens a new one. Keep the closed pull request's branch, because once it is deleted the next fetch proposes the same change again. Where the forge can't be asked, the branch counts as open until it is merged or deleted. A review another engine replica opened shows after this one's next pass.
- An item goes when its id has left the feed or upstream has retired it (`deprecated` or `unsupported`). An item with a person's edit stays.
- A file that doesn't parse is named in the feed's `problems`, and its items stay.
- A file skipped for its size or encoding is named there too. While there is one, only what upstream retired is removed.
- After a change of location, branch or directory, an item the new place doesn't show goes, whatever couldn't be read there.
- Two files that give one id different texts are both named, and the item stays as it was.
- A fetch that would stop more than `feeds.large_removal_rules` running rules, and more than `large_removal_share` of them, is held. Sync again and send the `stops_hash` you were shown as `confirm`. Where writes are reviewed nothing is held, and merging the pull request is the confirmation.
- A feed with `enabled: false` isn't fetched, and its rules run on.

Each fetch is bounded:

| Bound | Value |
|---|---|
| Bytes received, inflated or read | `feeds.max_bytes`, 256 MiB |
| Files and directories | `feeds.max_files`, 20,000 |
| One file | 1 MiB, else it is skipped and named |
| One git object | an eighth of `feeds.max_bytes` |
| Values in one YAML file | 200,000, nested at most 50 deep |
| Items in a catalogue | 20,000 |
| One whole fetch | `feeds.fetch_seconds`, 900 s |

A git feed takes the branch tip without its history and keeps no clone. Valhalla is asked for an uncompressed answer, and a compressed one fails the fetch.

## The pass

The pass turns the inputs on main into the generated rules and hunts. It runs at start, when an input changes and every `feeds.pass_seconds`, under one lease for all replicas.

- An item a group asks for is bound to each source. It becomes a condition, waits (no source can run it yet) or is rejected.
- A new rule is tried for each org, and runs for the orgs where it is quiet.
- A new version of a running rule replaces it where no org gets noisier than it accepts, and otherwise waits.
- A rule whose running version lost a column it reads is replaced at once, and tried again.
- A file it can't read stops the pass or its source and is named in the log. What runs keeps running.

A source gets rules when it is enabled, has its own table and has a schema. `sources_without_rules` on a feed lists the others with the reason.

## The trial

A trial counts a rule's matches in each of the last `trial.days` days, per `_org_id`, and writes no detection. An org is held when any of its ids matched more than `trial.max_a_day` in a day.

An org is ready once the source holds an event of its that loaded a day ago. `trial.days: 0` turns every rule on untried.

A trial reads as the hunt runner's user [under the rule role](../control-plane/rbac-clickhouse.md#a-hunt-rule-runs-under-the-same-policies), so row policies hold it to the org. A table with no tenant policy yet keeps its orgs waiting.

Trials run one statement at a time on half the cores, within `feeds.trial_memory_bytes` and `feeds.trial_seconds`.

## The generated hunt

A source has one generated hunt, `feeds_<source>`. A rule runs in it for an org when any group asks for that, so two groups that overlap change nothing.

```yaml
org_lists: {a: [acme, beta]}
rules:
  - {rule_name: wef_0f3a_1b2c3d, orgs: a, held: {beta: {matches: 4210}}}
```

`orgs` names the orgs the rule was tried for, and `held` those that don't run it. The hunt's cron, destinations and `enabled` are yours, and the hunt API takes changes to those alone. A hand-written hunt can't name a generated rule, so copy the rule without its `origin` block first. The runner reads many rules [in one statement](../deployment/hunt-runner-reliability.md#sigma-rules-run-in-batches).

Each detection carries the rule's author and tags as `rule_author` and `rule_tags`.

## Overrule the engine

`GET /api/v1/rule-decisions` lists what isn't running as asked, with its `state`:

| State | Meaning |
|---|---|
| `noisy` | the org's matches are over its limit |
| `unmeasured` | the trial failed, and is tried again daily |
| `version_waiting` | a newer version is noisier than the running one |
| `waiting` | no source can run it yet, or the org has no events a day old |
| `rejected` | the text can't run here |
| `name_taken` | a file the engine didn't write has the rule's name |

Each has the item's title and level. One about an org has the `limit` it accepts.

After a restart the rules take a while to load. A request that waits `feeds.read_wait_seconds` (20) for them answers 503 `feeds_loading` with `Retry-After: 30`. The load carries on, so a later request gets them. If it fails after every request has stopped waiting, the next request gets the error, such as 409 `file_unreadable`.

A rule group's `counts` say how many of its items run, are held or are idle. An item's `runs` give its state for each source and org it was tried for.

A choice, at `PUT /api/v1/feeds/{feed}/items/{item}/choice`, changes that:

```json
{"sources": {"wef": {"acme": {"limit": 5000}, "beta": {"stop": true}}}}
```

`limit` accepts up to that many matches a day in place of the feed's, and `stop` holds the rule. `off: true` runs the item nowhere, and `edit` runs your own text in place of upstream's.

## Remove things

Deleting an org takes it off every group, choice and generated hunt. A generated hunt never blocks removing a source, an org or a pack. A feed a group names can't be removed.

## Limits

- A trial judges the events there are. A rule for events an org starts sending later is bounded by the runner's cap alone.
- Generated rules share one schedule a source. One that is turned on may alert on the end of its trial window.
- What matched during the trial isn't alerted.
- One rule in two feeds runs twice.
- Correlation rules are rejected.
- Sigma filters aren't supported.
- A new tenant id of an org takes the org's rules at once.
- A lowered limit counts from the rule's next trial.

## Sigma: which sources take a rule

A rule goes to the sources whose `sigma` view names its product. A rule with no product goes to the sources that declare its category or service, or have their own entry for it. A declared `category` or `service` narrows what a source takes.

pySigma parses the rule, and the condition is written for ClickHouse with each test true or false on every event, never NULL.

- A test for an empty value (`field: ''`) also matches an event without the field, because ingest may drop an empty value. Where the source has no such field at all, the test matches nothing. Under `not` it matches only an event that holds a value.
- Text matches whatever its case, unless the rule uses `|cased`. `|re` keeps the pattern's own case rules.
- A column of any type is compared as text, so `EventID: 4688` finds a number or a string. `|gt` and `|lt` read the text as a number, and one that isn't a number matches nothing.
- A list column passes a test when any one of its values does.
- A list inside `_json` is compared as one text, `['a','b']`. `|contains` finds a value in it unless the value holds a backslash or a quote. A whole-value test doesn't find one.
- `|cidr` finds an IPv4 address in an IPv4, IPv6 or text column.

A rule a source can't run is `waiting` or `rejected`, with the reason:

- the source lacks a field the rule can't do without
- without a field the source lacks, the rule would match nothing, everything or more
- the rule is longer than a hunt can run
- the source's naming standard has no renaming for the rule's product
- the rule is a keyword rule (`- needle`), and no column holds the whole event as text
- the source can't tell the rule's log source apart

## Which events a log source means

A rule's `logsource` names a `category`, a `service` or both. The standard's default field map says which events each one means (`log_sources`), and the engine ANDs that test into the rule. A source's `sigma` view adds or replaces entries:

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

A rule waits on a source with no entry for it, or one lacking a field in every alternative of an entry. A field that resolves only to a path inside `_json` counts as there, because only an event can say. A log source test the pySigma mapping adds is left out, because the entries replace it. The `ecs` and `sigma` maps list entries and `cim` lists none.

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

## API and permissions

| Path | Permission |
|---|---|
| `/api/v1/feeds` and sync | `feeds:read`, `feeds:write` |
| a feed's items and choices | `rule_groups:read`, `rule_groups:write` |
| `/api/v1/rule-groups` and `/preview` | `rule_groups:read`, `rule_groups:write` |
| `/api/v1/rule-decisions` | `rule_groups:read` |

Feeds are for `admin`. `data_analyst` writes rule groups and choices. A caller bound to orgs sees the decisions of their own. See [the permission taxonomy](../control-plane/rbac-roles.md#23-permission-taxonomy).

## Query cost attribution + the cost leaderboard

This section and the next are not part of rule feeds.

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
