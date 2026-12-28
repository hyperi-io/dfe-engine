<!--
  Project:   dfe-engine
  File:      docs/data-plane/source-detections.md
  Purpose:   Rules, hunts and Sigma views -- the detection half of a source
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Detections on a source

A source owns its detections the same way it owns its schema: the SQL runs
against that source's table, so it sees exactly the columns the source
declared. The source itself is [source.md](source.md).

## Rules

A rule is one detection condition on a source's table. `POST /api/v1/rules` takes it as a full `SELECT ... FROM <db>.<table> WHERE ...` in `user_sql` (the FROM names the source table), as a `where_clause` (the part after WHERE) on a `source`, or as a structured `condition` on a `source`, one of the three. A [CEL](https://cel.dev/) ([spec](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md)) filter may be ANDed in beside any of them. [Why DFE uses CEL](https://github.com/hyperi-io/dfe-infra/blob/main/docs/design-principles.md#cel-what-it-is-and-why-dfe-uses-it) says what it is. The engine stores the WHERE it extracts, the source table and the original SQL, which is the file the hunt runner reads.

A save answers 422 `invalid_sql`, with each reason as `{message, position, suggestion}` in `sql_errors`, for any of these:

- a `source` no registered source carries
- an empty `where_clause`
- a `{...}` placeholder in it (the time window comes from the hunt schedule)
- a time bound the hunt window replaces
- anything past a row filter
- a condition over 240 KiB, which with the runner's own SQL would pass ClickHouse's 256 KiB query limit (about 1,000 pasted addresses fit)
- a call outside the row
- text the engine can't be sure ClickHouse reads the same way. Write strings in plain `'...'` quotes, comments as `-- ...` or `/* ... */`, and a name that is an SQL keyword or holds a symbol in backticks, as `` `from` ``
- a value given an alias, as in `lower(host) AS h`. Write the value out wherever the condition uses it
- `{window}` or `{unseen}` anywhere in the condition, since the runner fills them in
- a condition ClickHouse cannot plan against the source's table, or a table with no `_org_id` column

When ClickHouse fails on a value, a run, a preview and a hunt's executions give the error's name and code. The engine's log has its full text.

A bare name that is not a column of the table is answered by name, as in ``test` is not a column of this source's table. A field that isn't promoted to a column is read as `_json.test`.``, with ClickHouse's `clickhouse_code` and `clickhouse_error` beside it. A `_json` path that recent rows of the source never carried comes back as a warning, never a refusal.

```yaml
# rules/brute_force_login.yaml -- the filename stem is the rule's id
display_name: Brute Force Login Attempt
severity: high
source_db: dfe
source_table: winaudit
where_clause: "event_id = 4625"
original_sql: SELECT * FROM dfe.winaudit WHERE event_id = 4625
```

## Rule conditions

A `condition` is one test on a field, or `all` or `any` of several, nested to `x-dfe-max-nesting` groups. `negate` inverts a test or a group. The engine compiles it to `original_sql` and `where_clause` and stores it beside them, so `GET /api/v1/rules/{name}` returns the `condition` and the console reopens its builder on it. A rule saved as SQL or a `where_clause` has no condition, and a `PUT` with either drops one.

```json
{"all": [{"field": "user.name", "value": "bob"},
         {"field": "attempts", "operator": "gte", "value": 5}]}
```

| Operator | Value |
| --- | --- |
| `equals` (the default), `not_equals` | text or a number |
| `includes`, `starts_with`, `ends_with` | text, not empty |
| `lt`, `lte`, `gt`, `gte` | a number, or an ISO 8601 date or date-time |
| `in` | a list of texts or of numbers, at most 500 |
| `exists` | - |

An ISO 8601 operand is UTC unless it names a zone.

The `RuleCondition` schema in `openapi.json` publishes the operators, the kind of value each takes (`x-dfe-operand-kinds`) and the nesting limit.

A field is a column of the source table when the table has one by that name, otherwise a path inside `_json` (`_json.` in front is accepted). A path is read as the type of its operand.

- A row without the field fails every test but `exists` and `negate` does not change that so `exists` negated finds the rows that lack it.
- Every value is quoted and every field name is split into identifier parts so no operand reaches the SQL as text.
- The hunt window bounds time for every rule, so a condition cannot compare `_timestamp` or the other time columns with `lt`, `lte`, `gt` or `gte`. A save or preview says so.
- A text operand cannot hold `{window}` or `{unseen}`, which the runner fills in wherever they sit.
- A condition is always `source_type` `raw`.

A `cel_filter` name with no column reads from `_json` too, against the table the hunt binds the rule to.

## Previewing a rule

`POST /api/v1/rules/preview` takes `{source, condition, cel_filter?, cost_window_minutes?}` and runs what a save runs under the same org fence, then stops. Send `name` when editing a rule so the count follows the hunts that run it. A condition the save would refuse still answers 200, with the reasons in `sql_errors` or `matches_everything`.

```json
{"user_sql": "SELECT * FROM `dfe`.`winaudit` WHERE ...", "source_db": "dfe",
 "source_table": "winaudit", "where_clause": "...", "sql_errors": [],
 "matches_everything": null, "cost_estimate": {"estimated_rows": 2, "band": "ok"}}
```

## Importing a SELECT

`POST /api/v1/rules/import` takes `{sql}` and returns the fields a rule is saved with, saving nothing: `source`, `needs_source`, `from_table`, `where_clause`, `dropped` and `warnings`. The FROM becomes `source` when its table is a registered source in the data database, and otherwise `source` is null and the author picks one. A legacy `{{org_id}}.{{source_table_name}}` FROM always needs a pick. The column list, ORDER BY, LIMIT, OFFSET, SETTINGS, DISTINCT, a `{timestamp_condition}` placeholder and time bounds on timestamp columns are dropped, and each one is listed in `dropped` as written. GROUP BY, HAVING, a JOIN, a UNION, a WITH clause and a subquery in FROM answer 422 `import_refused` with the reason in `detail`.

A rule stored before sources were registered is read as the registered source its table names, and the engine log lists, at startup, every stored rule that names none. None is dropped.

`GET /api/v1/hunts?rule=<name>` lists the hunts with exactly that name in `rules`.

A hunt can only name a stored rule: `POST /api/v1/hunts` answers 422 `unknown_rule` for one that is not, and so does a `PUT` that adds one. Under review-required writes a rule is stored once its review merges, so a hunt naming it gets 422 until then. A hunt whose rule file is deleted afterwards stays editable, and its list row and detail carry `missing_rules`. They have an `error` as well where the runner can't fire it, and none where it fires the other rules: in a hunt with `org_lists` or a rule that came from Sigma. A hunt whose newest fire failed carries that fire's `error`, which names each rule the runner refused, until a fire completes.

A hunt write also runs each stored rule through the query check a rule save runs (422 `invalid_sql`, naming the rule), and reads the results table's columns from `system.columns` against the columns the runner inserts (422 `invalid_target`). The results table must be a MergeTree table or a materialized view. A Sigma propagate that binds hunts, and an action that moves a hunt to another results table, get the same results table check, for each stored Sigma hunt the propagate binds rules into as well.

## Hunts

A hunt groups rules, names the customers the rules read for, and holds the
schedule. The runner runs `rate` schedules: `anchored` hunts are recognised and
skipped.

```yaml
# hunts/windows_logins.yaml -- the filename stem is the hunt's id
name: Windows logins
schedule:
  mode: rate
  interval: 5m
customers: [acme]
rules: [brute_force_login]
```

The hunt runner runs each rule over the hunt's window and writes every matched row to the detection table.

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
  accTitle: L4 Detail -- Rule to detection table
  accDescr: A hunt groups rules and carries the schedule. The hunt runner runs each rule over the hunt's window and writes every matched row to the detection table.

  subgraph DEFINE["Define"]
    direction LR
    rules["<b>Rules</b>"]
    hunt["<b>Hunt</b>"]
    rules --> hunt
  end
  subgraph RUN["Run"]
    direction LR
    runner["<b>Hunt runner</b>"]
    detection[("<b>detection table</b>")]
    runner -->|matched rows| detection
  end
  DEFINE --> RUN
  class detection store
  class rules,hunt,runner part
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
  style DEFINE fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style RUN fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Rule to detection table.* Up: [Data plane](README.md).

Matches land in `<data database>.detection` unless the hunt
(`global_target_table_name`) or a rule entry (`target_table_name`) names another
table. How the runner scales is
[hunt-runner-scaling.md](hunt-runner-scaling.md), and how a person finds a
match is [hunt-match-delivery.md](hunt-match-delivery.md).

## Hunt customers

A hunt's `customers` are org names. The engine resolves each to the org's tenant ids when it saves the hunt and stores them as `customer_tenant_ids`, and the runner reads the rows with one of them in `_org_id` and no others. ClickHouse's own [org row policies](../control-plane/rbac-clickhouse.md#a-hunt-rule-runs-under-the-same-policies) hold a rule to the same ids. Every org create, update and delete stores that org's tenant ids afresh in each hunt naming it, as one deploy-repo change, before the org itself is written. A deleted org keeps its name in `customers` and loses its stored ids, so the hunt fails every fire as `unknown_customers` and holds its watermark until someone edits it. A hunt carrying a direct `query` instead of `rules` is trusted SQL from the operator-controlled deploy repo, and no customer holds it.

A hunt with `org_lists` can give each rule its own orgs. The entry's `orgs` names one of the lists, and `held` has a key for each org in it that the rule leaves out:

```yaml
org_lists: {a: [acme, beta], b: [acme]}
rules:
  - {rule_name: sigma_wef_0f3a, orgs: a, held: {beta: {matches: 4210}}}
  - {rule_name: sigma_wef_1b2c, orgs: b}
```

An entry with no `orgs` is for no org there, and is a miss. The API refuses to add one to an enabled hunt, to enable a hunt that has one, or to change such a hunt's customers. An org with no stored tenant ids is a [miss](../deployment/hunt-runner-reliability.md#sigma-rules-run-in-batches) for each rule listing it, and the rule still reads its others. A list the hunt doesn't have is a miss for that rule. With no org left to read, a fire does nothing and moves the watermark on.

In production+team the hunt change waits on review while the org is written at once. So an org create or update is refused with 409 `tenant_id_held` when it takes a tenant id a hunt reads for another org, on main or on an unmerged review branch. Merge or delete that branch, or edit the hunt, to release the id. A squash merge leaves the branch behind, so turn on the forge's auto-delete of merged head branches. The startup seed skips such an org, and one the forge cannot check, until the next boot.

Accepted residual: the runner keeps the hunts it loaded until its next reload (`--reload-every` ticks of `hunts.runner_poll_seconds`, 20 x 15 s = 300 s at the defaults, plus `huntRunner.gitSync.period` on Kubernetes), so a tenant id deleted and given to a new org inside that window can fire once on the old org's hunt.

A rule condition may not name `_org_id`, or read it through `*` or `COLUMNS('...')`, because the hunt picks the orgs: name them in its `customers`. A field of the record called `_org_id` is read as `_json._org_id`. A hunt's direct `query` is not a rule condition and may name it.

A caller who isn't granted every org may name only orgs their `hunt:write` reaches, else the write answers 403 `org_not_granted`. An edit that leaves the customers as stored is allowed. A Sigma run's `hunt_customers` are held the same way to `sigma:write`.

## Lookup databases

A rule condition reads its row and one more kind of table: a table of a database `hunts.lookup_databases` lists (`DFE_ENGINE_HUNTS_LOOKUP_DATABASES`, comma-separated, empty by default). The forms are `x IN (SELECT <columns> FROM <db>.<table> [WHERE <condition>])`, `x IN <db>.<table>` and `x IN (<db>.<table>)`, with `NOT` and `GLOBAL` as usual. Any other subquery, join, union or table after `IN` is refused when the rule is saved, in a governance action and when the runner compiles it.

The runner's ClickHouse user reads every org, so a listed database must hold shared reference data, such as threat-intel indicators, and no org's rows.

- Each of its tables must hold its rows itself, on a `MergeTree`-family, `Log`, `TinyLog`, `StripeLog`, `Memory` or `EmbeddedRocksDB` engine, with no `_org_id` column. A view, `Merge`, `Distributed`, `Set` or `Join` table is refused. The runner refuses to start while one is there, and stops at the reload that first finds one.
- The engine refuses to start too when ClickHouse answers at its start. When it does not, the engine starts with the check unrun and logs a warning, and the runner's check still applies.
- `system`, `information_schema` and the data database cannot be listed.
- The runner's ClickHouse user needs `SELECT` on each listed database: `GRANT SELECT ON <db>.* TO dfe_hunt_runner`.

## Sigma views

Sigma rules reference fields by standardised names (`SourceIP`, `CommandLine`,
`EventID`). Rather than carrying those names in the base schema, a source
declares a Sigma view and the engine generates it:

```sql
-- Auto-generated from the source schema + the sigma field mapping
CREATE VIEW {db}.{source}_sigma AS
SELECT
    source_ip AS SourceIP,
    dest_ip AS DestinationIP,
    user_name AS User,
    command_line AS CommandLine,
    event_id AS EventID,
    *
FROM {db}.{source}
```

The base schema stays ClickHouse-native, and the mapping is per-source because
different sources map differently. A view costs no storage. People query it.
Converted rules read the table, by the source's own mappings first ([sigma.md](sigma.md#which-field-a-rule-reads)).

```yaml
# In the source definition (a views entry with standard: sigma)
views:
  - standard: sigma
    taxonomy: windows                   # Sigma logsource product binding
    custom_mappings:                    # Per-source overrides (win over field_map)
      CommandLine: command_line
      ParentCommandLine: parent_cmd
```

The view deploys whether Sigma is on or off. Converting a Sigma rule is a beta behind `sigma.enabled`, default `false`, tracked in <https://github.com/hyperi-io/dfe-engine/issues/887>. A converted Sigma rule becomes a DFE rule tied to the source, querying its table. The provider pipeline that keeps the rule catalogue
current is [sigma.md](sigma.md). The mapping layer itself is
[field-mapping.md](field-mapping.md).
