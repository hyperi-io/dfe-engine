# DFE Engine API -- UI Integration Guide

How a frontend calls the DFE Engine REST API: auth, errors, paging, the routes a UI uses most, and the contract tooling.

## Quick Start

```bash
# Types for a client outside dfe-ui (dfe-ui imports @repo/dfe-engine-types)
npx openapi-typescript openapi/openapi.json -o src/types/api.d.ts

# Start Prism mock server for development
docker compose -f docker-compose.dev.yaml up prism

# API base URL
# Dev (Prism mock):  http://localhost:4010
# Local engine:      http://localhost:8000
# Production:        Proxied via Envoy Gateway
```

## Authentication

Every `/api/v1/*` endpoint but login and the OIDC sign-in routes needs a credential:

| Method | Header | Use Case |
|--------|--------|----------|
| JWT Bearer | `Authorization: Bearer <token>` | UI login flow |
| API Key | `X-API-Key: dfe_xxxx...` | Machine-to-machine |
| OIDC | The engine's sign-in (`/api/v1/auth/oidc/{provider}/login`) mints the JWT above | Production SSO |
| Proxy headers | `X-Oidc-Subject`, read only with `auth.trust_proxy_auth_headers` | An engine reachable only through an OIDC proxy |

### Login Flow

```typescript
// POST /api/v1/auth/login
const resp = await fetch('/api/v1/auth/login', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ username, password }),
});
const { access_token } = await resp.json();
// Use: { Authorization: `Bearer ${access_token}` }

// GET /api/v1/auth/me -- returns current user info + roles
// POST /api/v1/auth/refresh -- refresh token
```

## Error Handling

Every error is RFC 9457 `application/problem+json`, scalo's `Problem` in the spec:

```typescript
interface Problem {
  type: string;        // "about:blank"
  title: string;       // the status phrase
  status: number;
  detail?: string;     // what went wrong this time
  code?: string;       // machine-readable: "not_found", "conflict", "unauthorized"
  errors?: FieldError[];  // one per invalid field
  [extension: string]: unknown;  // e.g. conflicting_source on a match_conflict
}

interface FieldError {
  field: string;      // dotted path below its location: "schema_config.engine"
  location?: string;  // body, query, path, header or cookie
  detail: string;
  code?: string;      // "missing"
  pointer?: string;   // JSON Pointer, for a body field
}
```

| Status | Code | When |
|--------|------|------|
| 401 | `unauthorized` | Missing/invalid credentials |
| 403 | `forbidden` | Insufficient permissions |
| 404 | `not_found` | Resource doesn't exist |
| 409 | `conflict` | Duplicate name or match conflict |
| 412 | `etag_mismatch` | `If-Match` is stale. `etag` holds the current one |
| 413 | `payload_too_large` | Request body over `api.max_request_body_bytes` (4 MiB, `DFE_ENGINE_API_MAX_REQUEST_BODY_BYTES`), or over a file upload's limit |
| 422 | `validation_error` | Request body validation failed |
| 500 | `internal_error` | Unexpected server error |
| 503 | `not_configured` | Required backend not available |

## Pagination

Every list answers scalo's `Page<T>` (AIP-158). The schema and source lists add `objects`, a folder tree over every match.

```typescript
interface Page<T> {
  items: T[];
  next_page_token: string | null;  // null on the last page
  total_size?: number;
}
```

Query parameters: `page_size` (0 or absent is 50, above 1000 is cut to 1000), `page_token` (the previous `next_page_token`), `skip`, and `order_by` (`"display_name desc, name"`) on a list that sorts. A list's own filters, such as `search`, are bound into the token, so change them and start again from the first page.

Each list operation's `x-scalo.list` block in `openapi.json` says what it takes: the `order_by` fields and default, the `search` fields, and the `page_size` default and cap. Sortable lists get `<OperationId>OrderField` and `<OperationId>OrderBy` schemas, such as `SourcesListOrderField`, and filters with a fixed set of values are enums. Build list controls from the generated types, and an option the engine rejects fails `tsc`.

```typescript
const { data, fetchNextPage } = useInfiniteQuery({
  queryKey: ['sources'],
  queryFn: ({ pageParam }) =>
    fetch(`/api/v1/sources?page_size=50${pageParam ? `&page_token=${pageParam}` : ''}`).then(r => r.json()),
  getNextPageParam: (lastPage) => lastPage.next_page_token || undefined,
});
```

## Long-running operations

A request that starts slow work answers 202 with an AIP-151 `Operation` and a `Location` to poll: `GET /api/v1/operations/{operation}` until `done`, then read `response` or `error` (a `Problem`). `metadata` carries the progress.

## API surface

The tables below cover the routes a UI uses most. `openapi/openapi.json` lists every operation.

### Auth & RBAC (`/api/v1/auth/*`)

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/auth/login` | Login, returns JWT |
| POST | `/auth/refresh` | Refresh JWT |
| GET | `/auth/me` | Current user info |
| GET | `/auth/permissions` | Available permissions for current user |
| CRUD | `/auth/accounts` | Account management |
| CRUD | `/auth/groups` | Group + role management |
| CRUD | `/auth/roles` | Role definitions (`rbac/roles.yaml` under `DFE_CONFIG_DIR`) |
| GET | `/auth/roles/scopes` | RBAC permission scopes for role editors |
| CRUD | `/auth/api-keys` | API key management |
| CRUD | `/auth/oidc-providers` | OIDC provider configuration |
| POST | `/auth/oidc-providers/{name}/sync` | Force group sync. `status` says how it ended |
| GET | `/auth/oidc-providers/{name}/test` | Test provider connectivity |

A group's `source_id` and `source_provider` link it to an IdP group. The group form sets both through `POST` and `PUT /auth/groups`. A login through that provider asserting `source_id` takes the group's roles: for a `token_claim` provider sending names (Okta, dex, Keycloak) it is the group name the IdP sends. A `source_id` without a provider answers `422 missing_source_provider`, a taken one `409 conflict`, a malformed one `422 invalid_source_id` and an unknown or overlong provider `422 invalid_source_provider`. A group name that is another group's `source_id` or a `source_id` that is another group's name answers `409 identifier_taken`.

A group sync answers 200 with `created`, `updated`, `total`, `groups_skipped`, `error`, `skipped` and `status`. Key on `status` (`ok`, `partial`, `error`, `not_configured`, `user_token` or `skipped`), never on the text of `error` or `skipped`, which are for display.

### Sources (`/api/v1/sources`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/sources` | List sources (paginated) |
| POST | `/sources` | Create source |
| GET | `/sources/{name}` | Get source details |
| GET | `/sources/{name}/versions/{version}` | Get one version snapshot |
| GET | `/sources/{name}/columns` | Composed schema columns for a source version (a `Page` of columns. `?version=` source id, default `deployed_version`) |
| POST | `/sources/{name}/build` | Build DDL from a source version (`?version=` source id. Default `deployed_version`) |
| POST | `/sources/{name}/plan` | Dry-run deploy plan (`?version=` defaults to `current`. Not persisted) |
| POST | `/sources/{name}/deploy` | Apply plan DDL to ClickHouse and set `deployed_version` (`?version=` defaults to `current`) |
| PUT | `/sources/{name}` | Update source |
| PATCH | `/sources/{name}` | Set lifecycle state (`state: active\|dormant\|disabled`, or compat `enabled`). No new version. `409 match_conflict` if activating duplicates another non-disabled source's match |
| DELETE | `/sources/{name}` | Delete source |
| POST | `/sources/bulk` | Bulk action (`enable` / `disable` / `dormant` / `delete` / `deploy`) on listed sources |
| POST | `/sources/seed` | Seed defaults |

A PUT that omits `header`, `schema`, `views`, `transform`, `transport` or `archive` keeps the stored value. Send `null`, `[]` or `false` to clear one.

The landing source is engine-owned: it reads as `resource_type: core`, and POST,
PUT, PATCH and DELETE all answer `409 conflict`. Bulk reports it under `failed`
with that same code and carries on with the other sources in the call. A deploy of it applies no DDL: the shipped definition has no schema and answers `404 no_schema`, and one given a schema answers `409 conflict` before ClickHouse is touched. A `dry_run` still plans.

Artifact files: `source-builds/{name}.yaml` and `source-deploys/{name}.yaml` (per-version maps like `sources/{name}.yaml`). Plans are not persisted.

### Services (`/api/v1/services`)

Schema-less service config for Rust services (receiver, loader, archiver, etc.)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/services` | List service configs |
| GET/PUT/DELETE | `/services/{service}/{instance}` | CRUD per service+instance |
| POST | `/services/{service}/{instance}/validate` | Validate config |
| POST | `/services/seed` | Seed defaults |

### Hunts (`/api/v1/hunts`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/hunts/status` | Hunt runner liveness (`running`, `runners`) + hunt count |
| GET | `/hunts` | List configured hunts |
| POST | `/hunts/{name}/run` | Queue an ad-hoc run (202) |

### Queries (`/api/v1/queries`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/queries/views` | List parameterized views |
| GET | `/queries/views/namespaces` | List view namespaces |
| GET | `/queries/views/{label}` | View definition + parameters |
| POST | `/queries/views/{label}/execute` | Execute view -> JSON |
| POST | `/queries/raw` | Raw read-only query -> JSON. Needs `raw_query:execute`, which only `admin` holds |

View execution returns **JSON** (`QueryResponse`) with fields:
`rows`, `columns`, `row_count`, `query_duration_ms`, `has_more`,
`next_offset`, `request_id`.

### Sigma (`/api/v1/sigma`)

Sigma is a beta behind `sigma.enabled`, default `false`, and with it off every path below answers 404. Tracked in <https://github.com/hyperi-io/dfe-engine/issues/887>.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/sigma/mappings/{source}` | Sigma field mappings for a source |
| POST | `/sigma/views/{source}` | Generate Sigma view DDL |
| POST | `/sigma/views` | Generate all Sigma views |
| GET | `/sigma/logsource` | Find sources for a logsource selector |

### Schemas (`/api/v1/schemas`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/schemas` | List meta schemas (paginated `items` + path `objects` tree) |

### Pipeline (`/api/v1/pipeline`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/pipeline/templates` | List Vector templates |
| POST | `/pipeline/build` | Build pipeline manifests (202 + the operation to poll) |

### Operations (`/api/v1/operations`)

Long-running operations, such as pipeline builds and synthetic-data streams.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/operations` | List operations (filter by `kind`) |
| GET | `/operations/{operation}` | Get an operation. Poll it until `done` |
| POST | `/operations/{operation}/cancel` | Cancel a running operation |

There is no progress stream: poll the operation, and read `metadata` for progress.

### Other

| Method | Path | Purpose |
|--------|------|---------|
| CRUD | `/field-maps` | Field map management |
| CRUD | `/alerts/destinations` | Alert destination management |
| CRUD | `/orgs` | Organisation management. Your org cannot be deleted or disabled (`409 home_org`). No org may be named `unassigned` or list it among its org IDs (`422`), as it is the tenant of records that name no org while no org is named as yours |
| get, apply | `/system/organisation` | Your org, the organisation running the deployment, named by the setup wizard. Records that name no org land under its first tenant id, and a `PUT` recompiles the apps to match. `PUT` names a registered, enabled org (`422 unknown_org` otherwise) with `If-None-Match: *` the first time and `If-Match` after. `GET` answers `409 home_org_unreadable` for a doc it cannot read, which a `PUT` with `If-None-Match: *` replaces, as it does a doc naming an org no longer registered |
| list, get, apply, delete | `/orgs/{org}/ingest-credentials[/{credential}]` | An org's ingest credentials. `PUT` with `If-None-Match: *` mints the bearer token and returns it once, `If-Match` changes `orgs`, `default_org` and `listeners`. A binding the receiver could not hold answers `422 invalid_binding`. An update or delete that loses a race changes nothing and answers `412` when its own `If-Match` no longer matches, else `409 conflict` because another write won |
| POST | `/orgs/{org}/ingest-credentials/{credential}/rotate` | Mint a new token in place of the old one, returned once. A rotate that loses a race answers the same: `412` on an `If-Match` it sent, else `409 conflict` |
| POST | `/rules` | Create hunt rule |
| POST | `/rules/validate` | Validate rule |
| POST | `/rules/import` | Read a SELECT into a source and WHERE clause, writing nothing |
| POST | `/rules/preview` | Compile a rule condition and check it as a save would, writing nothing |
| GET | `/system/version` | Stack, engine, ui and every pinned app's version (the console footer) |
| GET | `/system/deployment` | Profile, transports, whether compiled routing reaches the running apps, and versions -- what a pane must not guess |
| GET | `/deployment/admin-links` | The admin UIs this deployment runs: name, purpose, URL and `up`/`down`/`unknown`. `admin` and `infra_admin` only (`deployment:admin_links:read`) |
| GET | `/sources/{name}/signals` | Records a minute and last arrival for one source |
| GET | `/system/settings` | Current settings |

## Governed Ops (curated actions - the operator dials)

The Governance screen is INVOKE-FIRST: operators see the shipped dials and
pull them. Defining dials is rare admin work (`governance:write`), done
through the guided flow below - never through free-text fields.

### Operator surface (list + invoke)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/governance/actions` | List defined actions (`governance:read`) |
| GET | `/governance/actions/{name}` | One action def incl `params` + `description` |
| POST | `/governance/actions/{name}/invoke?dry_run=true` | Preview: resolved diff, no commit |
| POST | `/governance/actions/{name}/invoke` | Apply (per-action `action:invoke:<name>` grant) |

Invoke body (only when the action declares params):
`{"params": {"level": "2x"}}`. Each param is CONSTRAINED - enum params list
their `values`, numerics set `min`/`max` - so render enum params
as a select and numerics as a bounded input. Never a free text box. A
violation returns 422 `invalid_params`.

The flow to render: pick action -> fill params from the constraints -> dry-run
-> show the old/new diff -> confirm -> invoke. On the response, surface
`review_required`/`pr_url` (production+team routes the change to a review PR)
as a success-with-review state, not an error. 409 `review_required` means no
forge is configured to open the PR.

### Admin surface (define - the guided wizard)

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/governance/admin/actions/validate` | Check a def: EVERY violation + would-be diff, no commit |
| POST | `/governance/admin/actions` | Define (`governance:write`). `required_action` optional |
| DELETE | `/governance/admin/actions/{name}` | Remove a def |
| GET | `/gitops/classes` | Class select (filter on `action_writable`) |
| GET | `/gitops/classes/{cls}/resources` | Resource select (gated by that class's `:read`) |
| GET | `/gitops/classes/{cls}/resources/{name}/vars` | Path select, with current values + `protected` |

Wizard flow: name/description -> per change: class select -> resource select
-> path select (show the current value beside each path) -> value input ->
validate (render `errors[]` + `diff[]`) -> save. Leave `required_action`
empty - the server derives `action:invoke:<name>`. Expose an override only
behind an advanced toggle.

### Closed sets in the contract (`x-dfe-enum-source`)

House rule: if the server will reject values outside a set, the contract
exposes the set. Three mechanisms, in order of preference:

1. Static set: a schema enum (e.g. repository `scope`). Generated types
   give a union. Render a select.
2. Dynamic set: the schema field holds an `x-dfe-enum-source`
   annotation naming the endpoint that enumerates its legal values:

   ```json
   "cls": {"x-dfe-enum-source": {"endpoint": "/api/v1/gitops/classes", "value_key": "name"}}
   ```

   `params` maps `{placeholder}` segments in the endpoint template to SIBLING
   fields of the same object (e.g. the `path` field's source depends on the
   chosen `cls` and `name`). `value_key` names the option field when the
   endpoint returns objects. Absent means the items are plain strings. Build
   ONE generic hook that resolves an annotated field to a select fed by a
   TanStack query - every annotated field then renders correctly for free.
3. Derived value: the field is optional and the server fills a documented
   default (e.g. `required_action`). Show the derived value, do not ask for it.

A free-text input for any of these is a contract bug - report it against the
engine rather than hiding it behind a UI that accepts anything.

## Usage (`/api/v1/usage`)

The numbers a deployment is sized and licensed on: cores deployed, worker-node cores, data ingested and events per second. Both endpoints need `usage:read` ([rbac.md](rbac.md#23-permission-taxonomy)) and read the usage rollup in ClickHouse.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/usage/overview` | Every metric per UTC day over the last 30 days, and its highest in the last 7 |
| GET | `/usage` | One metric per UTC day over a range, for the deployment or one org |

`/usage` takes these query parameters:

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `metric` | required | `cores_deployed`, `node_cores`, `ingested_bytes` or `events_per_second` |
| `from` | 29 days before `to` | First UTC day, `YYYY-MM-DD` |
| `to` | today (UTC) | Last UTC day, `YYYY-MM-DD` |
| `org` | all orgs | One registered org name |
| `granularity` | `day` | Only `day` exists |

`/usage/overview` takes none.

What each metric counts:

| Metric | Unit | A day is |
|--------|------|----------|
| `cores_deployed` | cores | The highest minute of the CPU requested by every running container on the cluster |
| `node_cores` | cores | The highest minute of the logical CPUs on the nodes running a container |
| `ingested_bytes` | bytes | The decoded payload bytes of records accepted at the first hop, summed over the day |
| `events_per_second` | events/s | The busiest minute of the day |

Only `ingested_bytes` and `events_per_second` are kept per org. The two core counts are counted for the deployment as a whole.

### Response

Both endpoints return a status for each metric:

- `measured`: the series holds a number.
- `not_measured`: the range holds no rows. The value is absent, never 0. Render it as "no data".
- `not_permitted`: the caller is held to its orgs and the metric is not kept per org.

The series holds one entry per UTC day that has a row, oldest first, so a gap is a missing entry. `highest_7d` is the highest day among today and the 6 days before. `latest` is the last entry in the series. `orgs` is empty for the whole deployment.

`GET /api/v1/usage/overview` as a platform caller:

```json
{
  "orgs": [],
  "from": "2026-09-20",
  "to": "2026-10-19",
  "highest_7d_label": "Highest in the last 7 days",
  "metrics": [
    {
      "metric": "cores_deployed",
      "label": "Cores deployed",
      "unit": "cores",
      "status": "measured",
      "highest_7d": {"day": "2026-10-17", "value": 38.5},
      "latest": {"day": "2026-10-19", "value": 36.0},
      "series": [{"day": "2026-09-20", "value": 31.0}, {"day": "2026-10-19", "value": 36.0}]
    }
  ]
}
```

The full response lists all four metrics in the order `cores_deployed`, `node_cores`, `ingested_bytes`, `events_per_second`, and the series is cut to two entries here. `/usage` returns one metric's fields at the top level (`metric`, `label`, `unit`, `status`, `granularity`, `orgs`, `from`, `to`, `highest`, `latest`, `series`), where `highest` is the highest day in the whole range.

### Who sees what

A caller whose grant reads every org sees the whole deployment and may name any registered org. A caller held to its orgs sees those orgs added together. Its core counts come back `not_permitted`, and naming an org it does not hold answers `403 org_not_granted`. Details are in [rbac-engine-reads.md](rbac-engine-reads.md#usage-reads).

### Errors

| Status | Code | When |
|--------|------|------|
| 403 | `org_not_granted` | A held caller names an org it does not hold, registered or not |
| 403 | `no_org` | A held caller holds no registered org |
| 422 | `unknown_metric` | `metric` is none of the four |
| 422 | `bad_range` | `from` is after `to` |
| 422 | `unknown_org` | A platform caller names an unregistered org |
| 422 | `not_per_org` | A platform caller names an org for `cores_deployed` or `node_cores` |
| 503 | `usage_unavailable` | ClickHouse could not read the usage tables |

Events per second over more than one tenant id (several orgs, or an org that declares several) is the busiest minute of their sum. The minute table keeps 7 days, so days older than that have no entry.

The CLI generates `dfe usage get` for `/usage` and `dfe usage overview list` for `/usage/overview`. The Observe "Overview" dashboard (`src/dfe_engine/hyperdx/dashboards/dfe-overview.json`) reads the same rollup for the whole deployment, without going through the API.

## Repository (UI preferences + small objects)

A scope-aligned small-object store for the UI: preferences (light/dark
mode), JSON docs, and small files. Scopes: `system` / `org` / `group` /
`user`. Backed by an engine-only ClickHouse table - never queried directly
by the UI.

### Preferences (the fast path)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/repository/preferences` | Effective merged preferences for the caller |
| PATCH | `/repository/preferences` | JSON merge-patch applied to the caller's USER layer |

GET returns the deep merge of the caller's layers - system, then each of
their orgs, then each of their groups, then the user layer (user wins per
key) - plus the user-layer etag:

```json
{ "preferences": { "theme": "dark", "brand": "hyperi" }, "etag": "2026-07-03T12:00:00.000+00:00" }
```

PATCH takes an RFC 7396 merge patch, writes ONLY the user layer, and
returns the same fields with the updated effective doc. `null` deletes a
user-layer key so the value falls back to the inherited layer. The theme
toggle is one call: `PATCH {"theme": "dark"}`.

```typescript
// One GET on boot, PATCH merge-patches after
const prefsQuery = useQuery({
  queryKey: ['preferences'],
  queryFn: () => fetch('/api/v1/repository/preferences').then(r => r.json()),
});

const patchPrefs = useMutation({
  mutationFn: (patch: object) =>
    fetch('/api/v1/repository/preferences', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }).then(r => r.json()),
  // Response IS the updated effective doc - no refetch needed
  onSuccess: (data) => queryClient.setQueryData(['preferences'], data),
});

patchPrefs.mutate({ theme: 'dark' });        // set
patchPrefs.mutate({ theme: null });          // clear -> inherit org/system value
```

Admin/settings UIs write the system/org/group preference layers through
the object endpoints below (namespace `preferences`, key `default`).

### Objects (generic)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/repository/objects/{scope}/{scope_id}/{namespace}` | List metadata (key, content_type, size, updated_by, updated_at, etag) |
| GET | `/repository/objects/{scope}/{scope_id}/{namespace}/{key}` | Raw bytes with stored `Content-Type` + `ETag` headers |
| PUT | `/repository/objects/{scope}/{scope_id}/{namespace}/{key}` | Store raw body (`Content-Type` header is kept. Default `application/octet-stream`) |
| DELETE | `/repository/objects/{scope}/{scope_id}/{namespace}/{key}` | Delete (204. 404 if absent) |

Path rules: `scope` is one of `system|org|group|user` (422 otherwise).
For `system` the `scope_id` MUST be `-`. `namespace` and `key` match
`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$` (422 otherwise).

Access: any authenticated user reads the system layer. Members read their
org and group layers and their user layer. Everything else needs the
`repository:read` / `repository:write` RBAC actions at the matching scope
(admins system-wide, org-wildcard admins within their org). Reads you
cannot see return 404 (existence stays hidden). Forbidden writes return 403.

### ETag semantics

Every stored object has an opaque etag (returned in the `ETag`
header and in metadata). Send `If-Match: <etag>` on PUT/PATCH for
optimistic concurrency - a mismatch returns
`412 {"code": "precondition_failed"}` with the current etag in the
`ETag` response header. Omit `If-Match` for last-write-wins.

### Size caps

| What | Limit | Over-limit response |
|------|-------|---------------------|
| Preferences doc (PATCH) | 256 KiB (`DFE_ENGINE_REPOSITORY_MAX_PREFS_BYTES`) | `413 {"code": "payload_too_large"}` |
| Object value (PUT) | 1 MiB (`DFE_ENGINE_REPOSITORY_MAX_OBJECT_BYTES`) | `413 {"code": "payload_too_large"}` |
| Library artefact version (POST) | 8 MiB (`DFE_ENGINE_DEPLOYMENT_LIBRARY_MAX_ARTIFACT_BYTES`) | `400 {"code": "invalid_content"}` |
| Dry run `limit` | 100 events (`DFE_ENGINE_TRANSFORM_DRY_RUN_MAX_EVENTS`) | `422 {"code": "validation_error"}` |
| Scaling `replica_count`, `max_replicas` | 1000 (`DFE_ENGINE_DEPLOYMENT_MAX_REPLICAS_CEILING`) | `400 {"code": "invalid_dial"}` |

## Types, the mock and drift

dfe-ui imports the generated types from `@repo/dfe-engine-types`, which the [sync workflow](type-safety-sync.md) keeps in step with `openapi.json`. A type reads off `paths`:

```typescript
import type { paths } from '@repo/dfe-engine-types';

type Source = paths['/api/v1/sources/{name}']['get']['responses']['200']['content']['application/json'];
```

`docker-compose.dev.yaml` runs Prism, digest-pinned, over `./openapi`:

```bash
docker compose -f docker-compose.dev.yaml up prism
```

Prism generates mock responses from the OpenAPI spec. Point the UI at
`http://localhost:4010` during development.

`tests/unit/test_openapi_spec_committed.py` fails CI when the committed spec, or
the route map built from it, differs from what the app generates. Regenerate and
commit after a route or model change:

```bash
uv run python scripts/generate_openapi.py
git diff --exit-code openapi/openapi.json openapi/openapi.e2e.json
```
