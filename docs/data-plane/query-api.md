# DFE Query API

A label-based query interface over ClickHouse parameterised views, with multi-tenant isolation, scope-based RBAC and native JSON responses.

---

## Overview

- Views by default - a view is referenced by label, and its SQL is a ClickHouse parameterised view deployed server-side. [Direct SQL](#direct-sql) is off unless an operator turns it on
- Mandatory tenant isolation - on a view, `org_id` is injected from the org the session's account or API key is bound to, and a caller can't override it. Its value is what that org's rows carry in `_org_id`: the org's one tenant id, or the org's name where it declares none. Compare it with `_org_id`, not with a column of org names
- Scope-based access control - `query:read` browses the views, `query:execute` runs them and `query:direct` runs direct SQL
- Declared parameters - the executor passes on the parameters the view declares and drops the rest, unvalidated, and ClickHouse checks their types
- Native JSON responses - dict rows via clickhouse-connect, no intermediate wire format

### Supported Datasources

The table lists each datasource, what it is and the wire format it returns.

| Datasource | Description | Wire Format |
| --- | --- | --- |
| `clickhouse` | ClickHouse: parameterised views, and direct SQL | JSON |
| `s3` | S3 bucket directory listing, on the raw route | JSON |
| `minio` | MinIO (S3-compatible) listing, on the raw route | JSON |

---

## Security Model

The view execute route checks `query:execute` and fetches the view through the executor. The executor then keeps the declared parameters, injects `org_id` and runs the view on ClickHouse.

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
sequenceDiagram
    accTitle: L4 Detail -- View execution
    accDescr: The client posts to a view's execute route. The API asks the executor for the view, which reads it from the catalog. The API then calls execute, and the executor keeps the declared parameters, injects org_id and runs the view on ClickHouse. The rows return to the executor, the result to the API and JSON to the client.
    participant client as Client
    participant api as Engine API
    participant executor as ViewExecutor
    participant catalog as ViewCatalog
    participant ch as ClickHouse
    client->>api: Execute view
    api->>executor: get_view
    executor->>catalog: Look up view
    catalog-->>executor: View definition
    executor-->>api: View definition
    api->>executor: execute
    executor->>ch: Run view
    ch-->>executor: Rows
    executor-->>api: Result
    api-->>client: JSON
```

*Figure 1. L4 Detail -- View execution. Each answer is drawn back to the system that asked.* Up: [Data plane](README.md).

The client request names the view in the URL path:

```json
{
  "params": {"severities": ["critical", "high"]},
  "options": {"limit": 500}
}
```

The server side is a ClickHouse parameterised VIEW, deployed
through the governed DDL path (gitops) and discovered by the engine's
`ViewCatalog` at runtime - there is no separate YAML query registry in the
engine. The executor passes on the parameters the view's placeholders
declare, and `org_id` is injected from the auth context. It does not check
that a required parameter is present or that a value fits its type, so
ClickHouse rejects those and the request fails 500 `query_error`.

### What the raw route runs

`POST /api/v1/queries/raw` lists a storage datasource (`s3:...` or `minio:...`) and runs no SQL. A query view or [direct SQL](#direct-sql) reads ClickHouse. The route needs `raw_query:execute`, which no built-in role but `admin` holds.

### The identity a view runs as

A view runs as `dfe_query_reader` (`query_views.restricted_user`), which holds `SELECT` on the data database and ClickHouse's introspection tables and no `SOURCES` grant, so `url()`, `s3()` and `remote()` are rejected. Its password is `DFE_ENGINE_QUERY_VIEWS_RESTRICTED_PASSWORD` when set, else the minted user's password: `DFE_ENGINE_CLICKHOUSE_QUERY_READER_PASSWORD` when the deployment provides one, else `ch/service/query_reader` in the engine's secrets store. Its profile pins `readonly=2`, so the executor sends no `readonly` setting. Until the reader has a password, the view routes answer 503 `reader_unprovisioned`.

---

## Architecture

A view and direct SQL run on ClickHouse, and a raw query lists object storage.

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
  accTitle: L4 Detail -- Query routes
  accDescr: A client calls the query routes. A view execution goes to the ViewExecutor, which runs the view on ClickHouse. Direct SQL goes to a direct SQL session, which runs it on ClickHouse as the group's user. A raw query goes to a datasource adapter, which lists S3 or MinIO.

  client["<b>HTTP client</b>"]

  api["<b>Query routes</b>"]

  subgraph handlers["Handlers"]
    direction TB
    executor["<b>ViewExecutor</b>"]
    session["<b>Direct SQL session</b>"]
    adapters["<b>Datasource adapters</b>"]
  end

  subgraph stores["Stores"]
    direction TB
    ch[("<b>ClickHouse</b>")]
    storage[("<b>S3 or MinIO</b>")]
  end

  client --> api
  api -->|view| executor
  api -->|sql| session
  api -->|raw| adapters
  executor --> ch
  session --> ch
  adapters --> storage
  class client ext
  class ch,storage store
  class api,executor,session,adapters part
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
  style handlers fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style stores fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 2. L4 Detail -- Query routes. The HTTP client box is the caller.* Up: [L3 Components -- API server](../api-server.md).

The executor looks each view up in the `ViewCatalog`, which discovers the views from ClickHouse and caches them for 60 seconds. Every route authenticates by JWT, OIDC headers or API key first.

---

## API Reference

All routes live under `/api/v1/queries`:

| Route | Scope | Purpose |
| --- | --- | --- |
| `GET /api/v1/queries/views` | `query:read` | list parameterized views (optional `?namespace=`). `?view=full` adds each one's SQL |
| `GET /api/v1/queries/views/namespaces` | `query:read` | list view namespaces |
| `GET /api/v1/queries/views/{label}` | `query:read` | one view definition with parameters |
| `POST /api/v1/queries/views/{label}/execute` | `query:execute` | execute a parameterized view |
| `POST /api/v1/queries/sql` | `query:direct` | [your own read-only SQL](#direct-sql), off by default |
| `POST /api/v1/queries/raw` | `raw_query:execute` | list a storage datasource |
| `GET /api/v1/queries/cost-leaderboard` | `query:read`, from a platform role | top query-cost consumers |

`{label}` is a view's label (`analytics/user_activity`) or its name (`dfe_v_analytics_user_activity`). A caller held to its orgs sees only the views that take `org_id`.

### Query cost attribution + the cost leaderboard

A ClickHouse query sent through the engine's `ClickHouseClientWrapper` carries a JSON `DfeQueryTags`
`log_comment` (`service`, plus `feature`, `kind` and `id` where set). The wrapper takes them from a
request-scoped `tags_context` (feature = the API route). The hunt worker stamps a hunt run's
statements itself (feature=hunts, id=the hunt). A materialised view over `system.query_log`
(dfe-schemas `tables/internal/query_log_archive`) lifts the tagged rows into
`<data database>.query_log_archive`, exploding the JSON into typed columns. dfe-schemas declares the
table as optional. `GET /api/v1/queries/cost-leaderboard` ranks the heaviest cost consumers (query
count, read rows/bytes, duration, peak memory) grouped by the attribution id. For `feature=hunts`
that is the hunt-cost leaderboard.

### Operator overview views

Six views (`dfe_v_overview_*.sql` in dfe-schemas `views/`) give an at-a-glance
operator picture: active sources, ingest volume by source, pipeline lag (p95),
detections over time, hunt-fleet health, and storage growth. The engine applies
them with the dfe-schemas manifest.

### Execute a view

```text
POST /api/v1/queries/views/analytics/user_activity/execute
Content-Type: application/json
Authorization: Bearer <jwt>

Request:
{
  "params": {
    "event_types": ["login", "logout"],
    "severities": ["critical", "high"]
  },
  "options": {
    "limit": 100,
    "offset": 0,
    "time_from": "2024-01-01T00:00:00Z",
    "time_to": "2024-01-31T23:59:59Z",
    "timeout_seconds": 30,
    "cache": true
  }
}

Response: JSON body (metadata embedded alongside rows, no custom headers)
{
  "rows": [ { "...": "..." } ],
  "columns": ["event_type", "timestamp"],
  "row_count": 100,
  "query_duration_ms": 42,
  "has_more": true,
  "next_offset": 100,
  "request_id": "req_abc123"
}
```

### Request models

<details>
<summary>The request model types</summary>

```typescript
interface ViewExecuteRequest {
  // View parameters (those the view declares are passed on)
  params?: Record<string, unknown>;

  // Execution options
  options?: QueryOptions;
}

interface RawQueryRequest {
  datasource: string;  // e.g. "s3:my-bucket"
  query: string;
  params?: Record<string, unknown>;
  options?: QueryOptions;
}

interface QueryOptions {
  // Pagination - offset-based
  limit?: number;      // 1-100000
  offset?: number;     // >= 0, default 0; a positive offset is not combinable with after_key

  // Pagination - keyset-based
  order_by?: string;            // Column to order and page by
  order_dir?: "asc" | "desc";   // Sort direction
  after_key?: string | number;  // order_by value of the previous page's last row
  tiebreak_by?: string;         // Second column ordering rows that tie on order_by
  after_tiebreak?: string | number;  // tiebreak_by value of that last row

  // Time bounds (for time-series queries)
  time_from?: string;  // ISO8601 datetime
  time_to?: string;    // ISO8601 datetime, defaults to now

  // Execution
  timeout_seconds?: number;  // 1 to 300, default 30. A view also stops at the lower of query_views.max_timeout (300) and max_execution_time (30)

  // Caching
  cache?: boolean;     // Allow cached results, default true

  // Accepted and ignored: views always run in the data database
  store?: string;
}
```

</details>

### Query Response Metadata

```typescript
interface QueryMetadata {
  row_count: number;
  query_duration_ms: number;
  query_label: string;
  datasource: string;
  store?: string;
  truncated: boolean;
  cached: boolean;
  cache_key?: string;
  explain_duration_ms?: number;
  request_id?: string;

  // Pagination info
  has_more: boolean;
  next_cursor?: string;
  next_offset?: number;
  total_count?: number;
}
```

---

## Pagination

The API pages by offset or by keyset. The rules, the paging diagram and the request bodies are in [query API pagination](query-api-pagination.md).

---

## Query Labels

A view is referenced by a label in `namespace/name` form, the label goes in the URL path, and the body holds `params` and `options`. `GET /api/v1/queries/views` lists the labels a deployment has, and `GET /api/v1/queries/views/namespaces` its namespaces.

```text
POST /api/v1/queries/views/analytics/user_activity/execute
```

---

## Direct SQL

An operator can let a group run its own read-only SQL against ClickHouse through `POST /api/v1/queries/sql`. It's off by default. The SQL runs as the group's ClickHouse user, so ClickHouse holds each statement to that group's rows and limits, and counts each person's quota.

It's for the operator's own accounts. An account of a customer organisation holds only its org's two groups, so it can't run direct SQL.

### Turning it on

Set `DFE_ENGINE_QUERY_VIEWS_DIRECT_SQL_ENABLED=true` (`query_views.direct_sql.enabled`). Leave tenant isolation on (`DFE_ENGINE_TENANT_ISOLATION_ENABLED`, on unless set to off): with it off the route answers 503 `group_unprovisioned`.

### Permission, group and tier

The route needs `query:direct`. Only its own name or a bare `*` grants it, so `admin` alone among the built-in roles holds it. The caller holds it through a group: as a member, by an OIDC groups claim or by an API key's `groups`.

- The groups granting `query:direct` must cover one organisation, or all of them the whole platform. An `admin` who also joins a one-org group gets 403 `no_single_org`.
- Of several such groups, the one with the widest tier runs the SQL, then the first by name.
- The group's `ch_tier` is `analyst_tier_1` (widest), `analyst_tier_2` (default) or `analyst_tier_3` (tightest). A hunt tier is rejected on a group holding `query:direct`.
- Setting `ch_tier` or `org_ids` needs `system:write`.

This example lets one identity provider group read one organisation, `acme`. Creating the group also needs a re-auth grant for it (`POST /api/v1/auth/reauth`). `okta` stands for a registered provider, and an Entra `source_id` is the group's object ID.

```text
POST /api/v1/auth/roles
{"name": "ai_analyst", "permissions": ["query:direct"], "scoped": true}

POST /api/v1/auth/groups
{
  "name": "ai-analysts",
  "roles": ["ai_analyst"],
  "source_provider": "okta",
  "source_id": "ai-analysts",
  "org_ids": ["acme"],
  "ch_tier": "analyst_tier_3"
}
```

A group without `org_ids` reads every organisation when its role isn't `scoped`. To hold a group to one organisation you need both:

| Role | `org_ids` on the group | The group reads |
| --- | --- | --- |
| `"scoped": true` | one organisation | that organisation |
| `"scoped": true` | none | nothing: it gets no ClickHouse user |
| unscoped | any or none | every organisation |

### One request and answer

```text
POST /api/v1/queries/sql
Authorization: Bearer <jwt>
Content-Type: application/json

{
  "sql": "SELECT toUInt32(count()) AS events FROM main WHERE _timestamp > now() - toIntervalHour({hours:UInt32})",
  "parameters": {"hours": 24},
  "limit": 100
}
```

```json
{
  "rows": [{"events": 1042}],
  "columns": ["events"],
  "row_count": 1,
  "query_duration_ms": 38,
  "has_more": false,
  "next_offset": null,
  "request_id": "0b9f6a1e-5c2d-4e8a-9f3b-7d1c2a6e4b10",
  "group": "ai-analysts",
  "org": "acme",
  "tier": "analyst_tier_3"
}
```

`sql` is one statement with no `FORMAT` clause. `parameters` fills its `{name:Type}` placeholders. A Decimal comes back as text, which keeps its digits, and a `WITH TOTALS` row is left out. `request_id` is the ClickHouse `query_id`, and `org` is empty for a group reading every organisation.

### Limits

| Limit | Set by |
| --- | --- |
| Rows | `limit`, else `query_views.default_limit` (1000), never over `query_views.max_limit` (100000). `has_more` says there were more |
| Result bytes | `query_views.direct_sql.max_result_bytes` (16 MiB, at most 256 MiB). `has_more` says there were more |
| Run time | The tier's `max_execution_time`, never over `query_views.max_timeout` (300 s) |
| Memory and hourly quota | The tier, in dfe-schemas `roles/clickhouse.yaml` |
| Length of `sql` | 262,144 characters |
| Size of `parameters` | 57,344 bytes once URL-encoded. Put a longer list in the SQL |

Each person has a quota count of their own. The API keys of one group share one. A statement that reads no table isn't counted, and the tier's run time and memory still hold it.

`next_offset` is never set: page with `LIMIT` and `OFFSET` in the SQL. Each statement sent to ClickHouse is audited as `query.direct_sql` with its `outcome`, without its SQL text.

### Errors

A ClickHouse failure carries `clickhouse_code`, `clickhouse_error` and a `request_id`. The engine logs the reason under that id, except for a syntax error, whose text can quote a row.

| Status | `code` | What to do |
| ---: | --- | --- |
| 400 | `syntax_error` | Fix the SQL at `position` (`line`, `column`), and send one statement with no `FORMAT` |
| 400 | `query_error` | Fix what `clickhouse_error` names |
| 400 | `reserved_setting` | Leave out the setting the message names |
| 400 | `not_permitted` | Leave out the function the message names, which sends data to another service |
| 403 | `forbidden` | Get `query:direct` through a group |
| 403 | `direct_sql_disabled` | Turn direct SQL on, or run a view |
| 403 | `no_group` | Join a group holding a role with `query:direct` |
| 403 | `no_single_org` | Use an account or API key whose granting groups cover one organisation, or all the whole platform |
| 403 | `tier_not_allowed` | Set the group's `ch_tier` to an analyst tier |
| 403 | `clickhouse_denied` | Remove the write, the ungranted read or the changed setting |
| 403 | `platform_only` | Leave out what the message names, such as `SETTINGS`, `EXPLAIN` or `system.tables`. Only a group covering the whole platform runs it |
| 422 | `limit_exceeded` | Select or scan less, or use a wider tier. A first row over the byte limit needs fewer columns |
| 422 | `result_too_deep` | Select fewer nested levels |
| 422 | `validation_error` | Fix the request body: unknown fields are rejected |
| 429 | `quota_exceeded` | Wait for the quota's hour to pass |
| 429 | `clickhouse_busy` | Retry shortly |
| 503 | `group_unprovisioned` | Try again in a minute. If it stays, check the engine log |
| 503 | `clickhouse_unreachable` | Retry, then check ClickHouse |

---

## Storage Listing

Directory listings run on the raw route against a storage datasource, so they need `raw_query:execute`. The datasource names the bucket (`s3:<bucket>` or `minio:<bucket>`), and `params` narrow it:

| Datasource | Params |
| --- | --- |
| `s3`, `minio` | `bucket`, `prefix`, `delimiter` |

The defaults are: `prefix` "" and `delimiter` "/".

```json
{
  "datasource": "s3:my-bucket",
  "query": "",
  "params": {"prefix": "data/2024/"},
  "options": {"limit": 100}
}
```

### Listing Result Schema

All storage adapters return a consistent JSON schema:

| Column | Type | Description |
| --- | --- | --- |
| `name` | string | File/directory name |
| `path` | string | Full path |
| `type` | string | "file" or "directory" |
| `size` | integer | Size in bytes (0 for directories) |
| `modified` | string \| null | Last modified time (ISO8601), null for directories |
| `etag` | string \| null | ETag (S3 only) |
| `storage_class` | string \| null | Storage class (S3 only) |
| `content_type` | string \| null | MIME type |

---

## Error Handling

A failure is an RFC 9457 problem response with a stable `code`. The table gives each status, its `code` and the cause in brief.

| HTTP Status | `code` | Cause |
| ---: | --- | --- |
| 400 | `invalid_options`, `invalid_datasource` | A bad paging option or unknown datasource |
| 403 | - | The caller lacks the route's scope or the view's org |
| 404 | `not_found` | No view with that label |
| 409 | `several_tenant_ids` | The view reads one tenant id and the caller's org has more than one |
| 422 | - | The request body fails the request model |
| 500 | `query_error` | The view or the listing failed |
| 503 | `reader_unprovisioned`, `service_unavailable`, `not_configured`, `not_available` | The reader has no password, ClickHouse can't be reached, the executor failed to build, or the cost leaderboard query failed |

- 400 `invalid_options`: for example a keyset cursor that does not parse or `after_key` with a positive `offset`.
- 400 `invalid_datasource`: the raw route names a datasource the engine has no adapter for.
- 403: the caller lacks the route's scope, or the view's org is not granted. Direct SQL has [its own errors](#errors).
- 422: for example `limit` above 100000.
- 500 `query_error`: includes a missing or mistyped view parameter. The engine log has its reason.
- 503 `reader_unprovisioned`: the restricted reader has no password yet. 503 `service_unavailable`: ClickHouse can't be reached. 503 `not_configured`: the view executor failed to build. 503 `not_available`: the cost leaderboard query failed, ClickHouse being unreachable included.

---

## Caching

Two distinct things, one implemented, one wire-format-only:

- View catalog cache (implemented): the `ViewCatalog` discovers view
  definitions from ClickHouse and caches them with a TTL (default 60s,
  `cache_ttl` on the catalog). A newly deployed view appears within one TTL.
  There is no invalidation endpoint - expiry is the mechanism.
- Result caching (wire format only): `QueryOptions.cache` and the
  `cached`/`cache_key` metadata fields exist in the request/response models,
  but no server-side result cache is implemented - the flag has no
  effect. Treat result caching as a client-side concern.

---

## RBAC Integration

Authorisation is scope-based, enforced by `require_action` on every route -
there is no per-query role list:

| Scope | Grants |
| --- | --- |
| `query:read` | browse the view catalog (list/get views, namespaces), and the cost leaderboard from a platform role |
| `query:execute` | execute views |
| `query:direct` | run [direct SQL](#direct-sql). Only `admin` holds it among built-in roles |
| `raw_query:execute` | list storage datasources. Only `admin` holds it among built-in roles |

Every query route answers 403 without the route's scope. The view execute route then injects `org_id` and runs the view.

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
  accTitle: L4 Detail -- View execution authorisation
  accDescr: An authenticated view execution is checked for the route's scope. Without it the answer is 403. With it the executor injects org_id from the auth context and runs the view on ClickHouse.

  subgraph check["Check"]
    direction LR
    request(["<b>Authenticated request</b>"])
    scope{"<b>Route scope?</b>"}
    deny(["<b>403</b>"])
  end
  subgraph runq["Run"]
    direction LR
    inject["<b>Inject org_id</b>"]
    run(["<b>Run on ClickHouse</b>"])
  end

  request --> scope
  check -->|yes| runq
  scope -.->|no| deny
  inject --> run
  class scope decision
  class deny error
  class request,inject,run part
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
  style check fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style runq fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 3. L4 Detail -- View execution authorisation. The arrow to 403 is the rejection.* Up: [Data plane](README.md).

Tenant isolation is structural, not per-query config: the executor injects
`org_id` from the authenticated context (never client-settable), and the
ClickHouse user's GRANTs + row policies bound what any deployment exposes.

---

## Wire Format

Every response is one JSON body (`Content-Type: application/json`), with each row a plain object.

Query metadata is returned as top-level fields alongside `rows` and `columns` in
the JSON response body - not in headers or a separate schema:

| Field | Description |
| --- | --- |
| `row_count` | Number of rows |
| `query_duration_ms` | Query execution time |
| `has_more` | View: the page held `limit` rows. Raw and direct SQL: more rows exist |
| `next_offset` | Offset for the next page (if `has_more`). Null for a view with its own `limit` parameter, which takes no offset |
| `request_id` | Request correlation ID |

On the view route `has_more` means more may follow. The raw route fetches one extra row so its `has_more` is exact and it never sets `next_offset`.

---

## Clients

No SDK is published. Any HTTP client calls the routes above with a bearer token or an API key. Inside the engine image, `dfe_engine.query.QueryClient` wraps the view execute route: [query-api-python.md](query-api-python.md).

---

## Security Properties

The table gives each security property and how it is achieved.

| Property | How Achieved |
| --- | --- |
| No SQL injection | A view takes parameters, never SQL |
| Tenant isolation | Mandatory `org_id` injection from the session's bound org |
| AuthZ | Scopes on every route |
| Least privilege | Views run as `dfe_query_reader`, direct SQL as the group's user |
| Resource limits | A view stops at the lower of `query_views.max_timeout` (300 s) and `max_execution_time` (30 s), and returns at most 100000 rows |
| No arbitrary queries by default | Only the views ClickHouse holds run, unless an operator turns on [direct SQL](#direct-sql) |
| Type safety | ClickHouse types each parameter |

- No SQL injection: the parameters go to a server-side parameterised view.
- AuthZ: `query:read` and `query:execute` for views, `query:direct` for direct SQL and `raw_query:execute` for listings.
- Least privilege: `SELECT` only and no `SOURCES` grant.
- Type safety: from the view's placeholder.

---

## References

- [ClickHouse parameterised views](https://clickhouse.com/docs/sql-reference/statements/create/view#parameterized-view)
- [ClickHouse](https://clickhouse.com/) - Analytics database
