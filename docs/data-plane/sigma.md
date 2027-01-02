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

One feed type ships, `sigma`. A default install has no feeds, groups or generated rules. The work runs through the API and the `dfe` CLI, and the console has no page for it. [How a Sigma rule reads a source](sigma-rules.md) says which sources take a rule and which fields it reads.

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
| `config/rule_tunings/<name>.yaml` | a Sigma Filter, which leaves events out of rules | a person or a pack |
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
- A file that doesn't parse, or is skipped for its size or encoding, is named in the feed's `problems`. The items read from that path, or from a file of the same name, stay. Every other removal goes ahead.
- An item holding a character the deploy repo can't keep is named there too, and stays as it was.
- After a change of location, branch or directory, an item the new place doesn't show goes, whatever couldn't be read there.
- Two files that give one id different texts are both named, and the item stays as it was.
- A fetch that would stop more than `feeds.large_removal_rules` running rules, and more than `large_removal_share` of them, is held. The feed's `last_fetch` lists them in `stops`, with each one's title in `stops_titles`. Sync again and send the `stops_hash` you were shown as `confirm`. Where writes are reviewed nothing is held, and merging the pull request is the confirmation.
- A feed with `enabled: false` isn't fetched, and its rules run on.

`DFE_ENGINE_FEEDS_MAX_BYTES` sets `feeds.max_bytes`, and every other `feeds` setting has a variable named the same way.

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

Each detection has the rule's author and tags as `rule_author` and `rule_tags`, where the hunt's target table has those columns. The shipped one does.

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

A person decides on `noisy`, `unmeasured`, `version_waiting` and `name_taken`. `waiting` and `rejected` need no decision, and `total_size` counts them too. The list takes no `filter`.

After a restart the rules take a while to load. A request that waits `feeds.read_wait_seconds` (20) for them answers 503 `feeds_loading` with `Retry-After: 30`. The load carries on, so a later request gets them. If it fails, only the requests still waiting get the error, such as 409 `file_unreadable`, and the next one loads them again.

A rule group's `counts` say how many of its items are `running`, `held` or `idle`. `to_decide` is how many a person has to decide on for one of its orgs or more, whichever of those three each is in. A read waits up to `feeds.count_wait_seconds` (1) for a newer count, then gives the last one, so it can be behind a recent edit where `/rule-decisions` never is. It is null until a first count is worked out, and from when a change is seen until the new one is. A caller bound to orgs gets the counts for theirs. An item's `runs` give its state for each source and org it was tried for.

A choice, at `PUT /api/v1/feeds/{feed}/items/{item}/choice`, changes that:

```json
{"sources": {"wef": {"acme": {"limit": 5000}, "beta": {"stop": true}}}}
```

`limit` accepts up to that many matches a day in place of the feed's, and `stop` holds the rule. `off: true` runs the item nowhere, and `edit` runs your own text in place of upstream's.

## Leave events out of a rule

A tuning keeps a rule and leaves out the events you name. It's a [Sigma Filter](https://github.com/SigmaHQ/sigma-specification/blob/v2.1.0/specification/sigma-filters-specification.md) in `config/rule_tunings/<name>.yaml`, and upstream's next text keeps it.

```yaml
title: Backup account
logsource:
  product: windows
  category: process_creation
filter:
  rules:
    - 6f3e2987-db24-4c78-a860-b4f4095a7095
  selection:
    User: 'CORP\svc_backup'
  condition: not selection
```

- An event has to meet the rule and the tuning's `condition`, as pySigma applies a filter. So `not selection` leaves the selection out, and `selection` keeps nothing else.
- `rules` lists rule ids, names or titles, or is `any` for every rule of the log source. The log source has to match in each case.
- A selection whose name starts with `_` isn't part of `them`, so name it in the condition.
- A new tuning takes effect on the next pass with no trial. A changed or removed one is tried first, as a new text of the rule is.
- Where the source lacks a field the tuning tests, a new rule waits. A running one goes on without the tuning, and `/rule-decisions` says why. Where that field's column was in the table and goes away, a rule somebody edited by hand goes on with the feed's own text.
- `User` takes an account as Windows writes it, in a rule too, where the naming standard keeps the domain in a field of its own, as `ecs` does. `User|endswith: '\svc_backup'` is that name in any domain, and `User|startswith: 'CORP\'` is the whole domain. An event with no domain never matches a test that names one.
- `cim` has no field for a domain, so there only a name in any domain can be tested. A source that maps `User` to a column of its own is tested for the account as written.
- A regular expression, more than one backslash, or `contains` with the backslash at either end is rejected where an account is split.
- A tuning that can't be read stops the pass, which names it.
- The values in a tuning show in the rule's SQL, which every org the rule runs for can read.

`PUT /api/v1/rule-tunings/{name}` writes one, and `dfe rule-tunings apply` does the same. The API takes names of up to 128 ASCII letters, digits, `_` and `-`, so change a file whose name has a `.` in the repo.

The answer names the first 100 rules it touches, of those a rule group asks for, and `touches_total` counts them all. For each of the 100, `left_out` says which sources can't take the tuning and why. `unreachable` lists files that can't be read, which can hide more rules.

## Remove things

Deleting an org takes it off every group, choice and generated hunt. A generated hunt never blocks removing a source, an org or a pack. A feed a group names can't be removed.

## Limits

- A trial judges the events there are. A rule for events an org starts sending later is bounded by the runner's cap alone.
- Generated rules share one schedule a source. One that is turned on may alert on the end of its trial window.
- What matched during the trial isn't alerted.
- One rule in two feeds runs twice.
- Correlation rules are rejected.
- A tuning applies to every org that runs the rule.
- A new tenant id of an org takes the org's rules at once.
- A lowered limit counts from the rule's next trial.

## API and permissions

| Path | Permission |
|---|---|
| `/api/v1/feeds` and sync | `feeds:read`, `feeds:write` |
| a feed's items and choices | `rule_groups:read`, `rule_groups:write` |
| `/api/v1/rule-groups` and `/preview` | `rule_groups:read`, `rule_groups:write` |
| `/api/v1/rule-tunings` | `rule_groups:read`, `rule_groups:write` |
| `/api/v1/rule-decisions` | `rule_groups:read` |

Feeds are for `admin`. `data_analyst` writes rule groups and choices. A caller bound to orgs sees the decisions of their own. Tunings apply to every org, so a caller bound to orgs can't read or write them. See [the permission taxonomy](../control-plane/rbac-roles.md#23-permission-taxonomy).
