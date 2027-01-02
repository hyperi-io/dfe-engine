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
|---|---|---|
| JWT Bearer | `Authorization: Bearer <token>` | UI login flow |
| API Key | `X-API-Key: dfe_xxxx...` | Machine-to-machine |
| OIDC | The engine's sign-in route | Production SSO |
| Proxy headers | `X-Oidc-Subject` | An engine reachable only through an OIDC proxy |

The OIDC sign-in is `/api/v1/auth/oidc/{provider}/login` and the engine mints the JWT above. Proxy headers are read only with `auth.trust_proxy_auth_headers`.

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
|---:|---|---|
| 401 | `unauthorized` | Missing/invalid credentials |
| 403 | `forbidden` | Insufficient permissions |
| 404 | `not_found` | Resource doesn't exist |
| 409 | `conflict` | Duplicate name or match conflict |
| 409 | `setting_refused` | An app setting can't be changed like this here. The `detail` names it |
| 412 | `etag_mismatch` | `If-Match` is stale. `etag` holds the current one |
| 413 | `payload_too_large` | Request body over the size limit |
| 422 | `validation_error` | Request body validation failed |
| 500 | `internal_error` | Unexpected server error |
| 503 | `change_unconfirmed` | The git server didn't confirm a write, so it may have landed. There is no `Retry-After`: read the resource before sending it again. Opening or closing a listener is safe to repeat, so that answers `service_unavailable` with one |
| 503 | `credentials_busy` | Another change to the ingest credentials, the API keys or the organisations is still running. The message names which. Retry after `Retry-After` seconds |
| 503 | `feeds_loading` | `/rule-decisions` while the rules load after a restart. Retry after `Retry-After` seconds |
| 503 | `not_configured` | Required backend not available |

A 413 means the body is over `api.max_request_body_bytes` (4 MiB, `DFE_ENGINE_API_MAX_REQUEST_BODY_BYTES`), or over a file upload's limit.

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

The auth routes, with `CRUD` meaning create, read, update and delete:

| Path | Method | Purpose |
|---|---|---|
| `/auth/login` | POST | Login, returns JWT |
| `/auth/refresh` | POST | Refresh JWT |
| `/auth/me` | GET | Current user info |
| `/auth/permissions` | GET | Available permissions for current user |
| `/auth/accounts` | CRUD | Account management |
| `/auth/groups` | CRUD | Group + role management |
| `/auth/roles` | CRUD | Role definitions |
| `/auth/roles/scopes` | GET | RBAC permission scopes for role editors |
| `/auth/api-keys` | CRUD | API key management |
| `/auth/oidc-providers` | CRUD | OIDC provider configuration |
| `/auth/oidc-providers/{name}/sync` | POST | Force group sync. `status` says how it ended |
| `/auth/oidc-providers/{name}/test` | GET | Test provider connectivity |

Role definitions are in `rbac/roles.yaml` under `DFE_CONFIG_DIR`.

A group's `source_id` and `source_provider` link it to an IdP group. The group form sets both through `POST` and `PUT /auth/groups`. A login through that provider asserting `source_id` takes the group's roles: for a `token_claim` provider sending names (Okta, dex, Keycloak) it is the group name the IdP sends. A `source_id` without a provider answers `422 missing_source_provider`, a taken one `409 conflict`, a malformed one `422 invalid_source_id` and an unknown or overlong provider `422 invalid_source_provider`. A group name that is another group's `source_id` or a `source_id` that is another group's name answers `409 identifier_taken`.

A group sync answers 200 with `created`, `updated`, `total`, `groups_skipped`, `error`, `skipped` and `status`. Key on `status` (`ok`, `partial`, `error`, `not_configured`, `user_token` or `skipped`), never on the text of `error` or `skipped`, which are for display.

### Sources (`/api/v1/sources`)

A PUT that omits `header`, `schema`, `views`, `transform`, `transport` or `archive` keeps the stored value. Send `null`, `[]` or `false` to clear one.

| Path | Method | Purpose |
|---|---|---|
| `/sources` | GET, POST | List (paginated), create |
| `/sources/{name}` | GET, PUT, PATCH, DELETE | Get, update, set state, delete |
| `/sources/{name}/versions/{version}` | GET | Get one version snapshot |
| `/sources/{name}/columns` | GET | Composed schema columns for a version |
| `/sources/{name}/build` | POST | Build DDL from a source version |
| `/sources/{name}/plan` | POST | Dry-run deploy plan, not persisted |
| `/sources/{name}/deploy` | POST | Apply plan DDL, set `deployed_version` |
| `/sources/bulk` | POST | Bulk action on listed sources |
| `/sources/seed` | POST | Seed defaults |

- `columns` answers a `Page` of columns. `?version=` takes a source id and defaults to `deployed_version`.
- `build` takes `?version=` (a source id) and defaults to `deployed_version`.
- `plan` takes `?version=`, which defaults to `current`.
- `deploy` applies the plan DDL to ClickHouse and sets `deployed_version`. `?version=` defaults to `current`.
- `PATCH` sets the lifecycle state (`state: active|dormant|disabled`, or compat `enabled`) and makes no new version. It answers `409 match_conflict` if activating duplicates another non-disabled source's match.
- `bulk` takes one action for the listed sources: `enable`, `disable`, `dormant`, `delete` or `deploy`.

The landing source is engine-owned: it reads as `resource_type: core`, and POST,
PUT, PATCH and DELETE all answer `409 conflict`. Bulk reports it under `failed`
with that same code and carries on with the other sources in the call. A deploy of it applies no DDL: the shipped definition has no schema and answers `404 no_schema`, and one given a schema answers `409 conflict` before ClickHouse is touched. A `dry_run` still plans.

Artifact files: `source-builds/{name}.yaml` and `source-deploys/{name}.yaml` (per-version maps like `sources/{name}.yaml`). Plans are not persisted.

### Services (`/api/v1/services`)

Schema-less service config for Rust services (receiver, loader, archiver, etc.)

| Path | Method | Purpose |
|---|---|---|
| `/services` | GET | List service configs |
| `/services/{service}/{instance}` | GET/PUT/DELETE | CRUD per service+instance |
| `/services/{service}/{instance}/validate` | POST | Validate config |
| `/services/seed` | POST | Seed defaults |

### Hunts (`/api/v1/hunts`)

Hunts run on the hunt runner (see [Hunt runner](../hunt-runner.md)) so the API lists them, reports its liveness and queues ad-hoc runs.

| Path | Method | Purpose |
|---|---|---|
| `/hunts/status` | GET | Hunt runner liveness (`running`, `runners`) + hunt count |
| `/hunts` | GET | List configured hunts |
| `/hunts/{name}/run` | POST | Queue an ad-hoc run (202) |

### Queries (`/api/v1/queries`)

View execution returns JSON (`QueryResponse`) with fields `rows`, `columns`, `row_count`, `query_duration_ms`, `has_more`, `next_offset` and `request_id`.

| Path | Method | Purpose |
|---|---|---|
| `/queries/views` | GET | List parameterized views |
| `/queries/views/namespaces` | GET | List view namespaces |
| `/queries/views/{label}` | GET | View definition + parameters |
| `/queries/views/{label}/execute` | POST | Execute view -> JSON |
| `/queries/sql` | POST | Your own read-only SQL -> JSON |
| `/queries/raw` | POST | Storage listing -> JSON |

[Direct SQL](../data-plane/query-api.md#direct-sql) needs `query:direct` and is off by default. A listing needs `raw_query:execute`, which only `admin` holds among built-in roles.

### Rule feeds (`/api/v1/feeds`, `/rule-groups`, `/rule-decisions`)

| Path | Method | Purpose |
|---|---|---|
| `/feeds` | GET | The feeds and what each last fetched |
| `/feeds/{feed}` | GET, PUT, DELETE | One feed |
| `/feeds/{feed}/sync` | POST | Fetch a feed now |
| `/feeds/{feed}/items` | GET | The catalogue a feed brought |
| `/feeds/{feed}/items/{item}` | GET | One item, with its text and where it runs |
| `/feeds/{feed}/items/{item}/choice` | GET, PUT, DELETE | Overrule the engine for one item |
| `/rule-groups` | GET | Which items run for which orgs, how many do and how many wait on a person |
| `/rule-groups/{name}` | GET, PUT, DELETE | One group |
| `/rule-groups/preview` | POST | The items a group would ask for, writing nothing |
| `/rule-tunings` | GET | What is left out of the rules, and the rules each one touches |
| `/rule-tunings/{name}` | GET, PUT, DELETE | One tuning, a Sigma Filter |
| `/rule-decisions` | GET | What isn't running as asked, and why |

A feed or group answer's `pack` names the installed pack it came with. It is null for one no pack installed, where the pack's install record can't be read, and where `GET /packs` wouldn't show the caller that pack.

[Rule feeds and rule groups](../data-plane/sigma.md) says how they work.

### Packs (`/api/v1/packs`)

`GET /packs` and `GET /packs/{name}` give each pack a `review`: `{branch, change, url}` for a change waiting for review, where `change` is `install`, `update` or `remove`. It is the newest review opened for that pack, and null where none waits or the engine can't read the review branches.

`url` is null in the list. The single read gives the open PR, or null where the forge has none.

- A review this engine replica holds is on the next read. One another replica holds shows once this one next fetches the deploy repo, which it does on a write, when main moves and, where writes are reviewed and there is a rule feed, on each rule pass.
- A review closed without merging shows until its branch is deleted. So does one squash-merged after the pack's install record changed on main.

The single read's `contents` lists what the pack installed, from its install record, whatever version the engine ships now. For a pack not installed, it is the content an install would bring. It is null where the record or the shipped folder can't be read, and for a caller who doesn't read every org.

### Schemas (`/api/v1/schemas`)

Meta schemas are YAML under `config/schemas/definitions/`.

| Path | Method | Purpose |
|---|---|---|
| `/schemas` | GET | List meta schemas (paginated `items` + path `objects` tree) |

### Pipeline (`/api/v1/pipeline`)

A pipeline build is a long-running operation (see [Long-running operations](#long-running-operations)).

| Path | Method | Purpose |
|---|---|---|
| `/pipeline/templates` | GET | List Vector templates |
| `/pipeline/build` | POST | Build pipeline manifests (202 + the operation to poll) |

### Operations (`/api/v1/operations`)

Long-running operations, such as pipeline builds and synthetic-data streams.

| Path | Method | Purpose |
|---|---|---|
| `/operations` | GET | List operations (filter by `kind`) |
| `/operations/{operation}` | GET | Get an operation. Poll it until `done` |
| `/operations/{operation}/cancel` | POST | Cancel a running operation |

There is no progress stream: poll the operation, and read `metadata` for progress.

### Other

`CRUD` means create, read, update and delete.

| Path | Method | Purpose |
|---|---|---|
| `/field-maps` | CRUD | Field map management |
| `/alerts/destinations` | CRUD | Alert destination management |
| `/orgs` | CRUD | Organisation management |
| `/system/organisation` | get, apply | Your org, named by the setup wizard |
| `/orgs/{org}/ingest-credentials[/{credential}]` | list, get, apply, delete | An org's ingest credentials |
| `/orgs/{org}/ingest-credentials/{credential}/rotate` | POST | Mint a new token in place of the old one |
| `/orgs/{org}/ingest-credentials/{credential}/previous-token` | DELETE | End the old token a rotate with `keep_previous` left working |
| `/ingest/listeners` | list | Which receiver listeners need a token, and how many credentials hold one |
| `/ingest/listeners/{listener}/close` | POST | Make a listener need a token |
| `/ingest/listeners/{listener}/open` | POST | Open a closed listener no credential lists |
| `/rules` | POST | Create hunt rule |
| `/rules/validate` | POST | Validate rule |
| `/rules/import` | POST | Read a SELECT into a source and WHERE clause |
| `/rules/preview` | POST | Compile and check a rule condition |
| `/system/version` | GET | Stack, engine, ui and pinned app versions |
| `/system/deployment` | GET | Profile, transports, routing state and versions |
| `/deployment/admin-links` | GET | The admin UIs this deployment runs |
| `/sources/{name}/signals` | GET | Records a minute and last arrival for one source |
| `/system/settings` | GET | Current settings |

- Your org cannot be deleted or disabled (`409 home_org`). No org may be named `unassigned` or list it among its org IDs (`422`), as it is the tenant of records that name no org while no org is named as yours.
- `/system/organisation` is your org, the organisation running the deployment, named by the setup wizard. Records that name no org land under its first tenant id, and a `PUT` recompiles the apps to match.
- A `PUT` to `/system/organisation` names a registered, enabled org (`422 unknown_org` otherwise) with `If-None-Match: *` the first time and `If-Match` after. `GET` answers `409 home_org_unreadable` for a doc it cannot read, which a `PUT` with `If-None-Match: *` replaces, as it does a doc naming an org no longer registered.
- An ingest credential `PUT` with `If-None-Match: *` mints the bearer token and returns it once. `If-Match` changes `orgs`, `default_org`, `listeners` and `relay`. A binding the receiver could not hold answers `422 invalid_binding`.
- An ingest credential with `wec` signs Windows hosts in, so its create returns no `token` and `rotated_at` is null. Every write needs system scope (`403 forbidden`), and a rotate answers `409 no_token`. A write answers `409 wec_certificate_unset` until the deployer names a server certificate, and `409 wec_hosts_taken` where another credential takes the same hosts.
- An ingest credential with `relay` is a remote site's. Only a caller whose grant covers every org sees or writes one, and anyone else gets `404`. `relay` takes the place of `orgs` and `default_org`, which read back empty. Its `listeners` are `http`, `otlp` or both, and `http` alone where it names none. A delete answers `409 site_forwarded` while another site forwards to it. A source write or delete that would stop a site writing the source answers `409 source_bound`, or `409 setting_refused` to a caller who may not list the credential. A create or change answers `409 relay_unsupported` where the deployed dfe-receiver reads no `relay`.
- While a dfe-receiver, dfe-loader or transform setting could lose a remote site's records, creating a `relay` credential or adding a listener to one answers `409 relay_delivery_unsafe`, on a dry run too. So does either on Kubernetes before the charts deploy the apps for remote sites. Once one exists, any write or delete of one of their overlays that adds such a setting answers the same, a config `PUT`, a routing sync and a pack plan included. The `detail` names each setting to change ([the list](../data-plane/source-routing.md#settings-that-keep-a-sites-records-safe)). A sync that runs behind another write reports it in `apps_sync_error`, and an action answers `422 invalid_document`.
- An org delete answers `409 org_bound` while another org's ingest credential binds the org or writes to it, or another org's site forwards to one it owns. Any org's delete answers the same while an ingest credential file doesn't load. The `detail` names the credential or file only to a caller whose grant covers every org.
- While an org delete runs, an ingest credential write that depends on the org answers `409 conflict`.
- Creating, changing, rotating or deleting an ingest credential, or ending its old token, needs `X-DFE-Reauth` on a dry run too: a grant from `POST /auth/reauth` of kind `credential` for its id (`403 reauth_required`). An API key needs none.
- Changing, rotating or deleting an ingest credential needs write access to every org it covers. Without it the request answers as for an id the caller can't see.
- A rotate with `keep_previous=true` leaves a `relay` credential's old token working, and `previous_token_live_since` says since when. A second answers `409 previous_token_live` until `DELETE .../previous-token?previous_token_id=<id>`, with the `previous_token_id` the credential reads. An id that isn't the old token answers `404`, so a repeat never ends a later one. A rotate with `keep_previous=true` answers `422` for any other kind of credential.
- An ingest credential update or delete that loses a race changes nothing and answers `412` when its own `If-Match` no longer matches, else `409 conflict` because another write won. The exception is a delete that has revoked the token by then.
- A credential delete revokes the token before it removes the credential, so one that answers `503` leaves the credential there to delete again. A credential another write changes by then is kept without that token and answers `409 conflict`. A rotate gives it a new one.
- An org disable or delete, and an edit that drops a listener, take the token off the receiver before the record changes. A `503` there leaves the record, so send the request again.
- A create with no dfe-receiver in the deploy repo answers `201`, and `apps_sync_error` says no receiver has the credential yet. One deployed later gets it on the engine's next sync (`gitops.converge_interval_seconds`).
- A stored update answers `200`, and `apps_sync_error` says when the receiver's bearer secrets were not rewritten.
- An org update that changes `org_ids` or `enabled` answers `restart_required` and `apps_sync_error` as a credential write does.
- A refused create or edit opens again each listener it closed. Where it can't, its answer names the listeners still closed.
- A listener stays closed after its last credential goes. A delete answers `closed_listeners`, and `dry_run` returns them without deleting. On `http` the engine's own synthetic-data token still gets in.
- A credential delete, an edit that drops a listener, and an org disable or delete answer `503 service_unavailable` when the closed list can't be stored in the deploy repo. The `detail` says what to do, and `Retry-After` is sent only where a retry can work. A rotate never needs the list.
- An org disable or delete stopped after its first check says what had already changed. Send it again once the cause in the `detail` is cleared.
- An org delete that can't finish removing what is bound to the org, such as its groups or its place in a pack, answers `500` and says the org is gone. A create under that name removes them first, and answers `503` when it cannot.
- An org delete where a file of those groups, or an API key, account, sign-in provider or pack record file, does not load answers `503` and changes nothing.
- `GET /orgs` leaves out an org whose file does not load, and a write that needs the file answers `503` naming it.
- Until the deploy repo is cloned, a write that needs the list answers `503` with `Retry-After`.
- `GET /ingest/listeners` sets `closed_reason` on each listener when the list can't be read, which reads every one as closed.
- `receiver_in_step` is true only where the receiver's config holds the auth block the listener should have, in the deploy repo as this engine last had it and in the file a Compose stack renders. A dry run answers null.
- `credentials` names those in orgs the caller reads, so it can be shorter than `credential_count`.
- On a deployment that renders the app config itself, `GET /ingest/listeners` sets `restart_required` on a listener whose change the receiver takes only at a restart. It clears once the receiver's telemetry reports a start after the change. With no telemetry it stays set.
- A listener is every org's, so an operator closes it before an org's admin adds a credential to it. Below system scope, an apply that lists an open listener answers `409 listener_open` and changes nothing.
- A caller holding `org:ingest_credentials:write` at system scope also closes a listener by applying a credential that lists it.
- `close` and `open` need `org:ingest_credentials:write` at system scope and a re-auth grant of kind `setting`, target `ingest_listeners`. `open` answers `409 listener_in_use` while a credential lists the listener, and `409 ingest_credentials_unreadable` while a credential file can't be read, naming the file only to a caller who reads every org.
- `close` and `open` also answer `409 ingest_listeners_unreadable` while the closed list can't be read, and `409 conflict` when another write got there first. Both answer `503` when the list can't be saved. `open` answers `503` too while a credential naming an org whose file does not load lists the listener.
- A rotate returns the new token once. One that stands although the receiver's bearer secrets were not rewritten answers `200` with the token and says so in `apps_sync_error`. A rotate that loses a race answers the same: `412` on an `If-Match` it sent, else `409 conflict`.

`/rules/import` writes nothing and `/rules/preview` checks the condition as a save would and writes nothing. `/system/version` feeds the console footer. `/system/deployment` also says whether compiled routing reaches the running apps. It is what a pane must not guess. `/deployment/admin-links` returns each admin UI's name, purpose, URL and `up`, `down` or `unknown`. It is for `admin` and `infra_admin` only (`deployment:admin_links:read`).

## Governed Ops (curated actions - the operator dials)

The Governance screen is INVOKE-FIRST: operators see the shipped dials and
pull them. Defining dials is rare admin work (`governance:write`), done
through the guided flow below - never through free-text fields.

### Operator surface (list + invoke)

An operator lists and invokes actions here and defines none.

| Path | Method | Purpose |
|---|---|---|
| `/governance/actions` | GET | List defined actions (`governance:read`) |
| `/governance/actions/{name}` | GET | One action def incl `params` + `description` |
| `/governance/actions/{name}/invoke?dry_run=true` | POST | Preview: resolved diff, no commit |
| `/governance/actions/{name}/invoke` | POST | Apply (per-action `action:invoke:<name>` grant) |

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

Defining an action needs `governance:write`.

| Path | Method | Purpose |
|---|---|---|
| `/governance/admin/actions/validate` | POST | Check a def: EVERY violation + would-be diff, no commit. `not_shown` names each class/name left out of the diff because the caller may not read it |
| `/governance/admin/actions` | POST | Define (`governance:write`). `required_action` optional |
| `/governance/admin/actions/{name}` | DELETE | Remove a def |
| `/gitops/classes` | GET | Class select (filter on `action_writable`) |
| `/gitops/classes/{cls}/resources` | GET | Resource select, as that class's own route lists it |
| `/gitops/classes/{cls}/resources/{name}/vars` | GET | Path select, with current values + `protected` |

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

The numbers a deployment is sized and licensed on: cores deployed, worker-node cores, data ingested and events per second. Both endpoints need `usage:read` ([rbac-roles.md](rbac-roles.md#23-permission-taxonomy)) and read the usage rollup in ClickHouse.

| Path | Method | Purpose |
|---|---|---|
| `/usage/overview` | GET | Each metric per UTC day (30 days) and its 7-day high |
| `/usage` | GET | One metric per UTC day over a range |

`/usage` answers for the deployment or for one org.

`/usage` takes these query parameters:

| Parameter | Default | Meaning |
|---|---|---|
| `metric` | required | One of the four metrics below |
| `from` | 29 days before `to` | First UTC day, `YYYY-MM-DD` |
| `to` | today (UTC) | Last UTC day, `YYYY-MM-DD` |
| `org` | all orgs | One registered org name |
| `granularity` | `day` | Only `day` exists |

`/usage/overview` takes none.

Each metric is one number per UTC day.

| Metric | Unit |
|---|---|
| `cores_deployed` | cores |
| `node_cores` | cores |
| `ingested_bytes` | bytes |
| `events_per_second` | events/s |

- `cores_deployed`: the highest minute of the CPU requested by every running container on the cluster.
- `node_cores`: the highest minute of the logical CPUs on the nodes running a container.
- `ingested_bytes`: the decoded payload bytes of records accepted at the first hop, summed over the day.
- `events_per_second`: the busiest minute of the day.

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

Usage errors are RFC 9457 problems, as in [Error Handling](#error-handling).

| Code | Status | When |
|---|---:|---|
| `org_not_granted` | 403 | A held caller names an org it does not hold |
| `no_org` | 403 | A held caller holds no registered org |
| `unknown_metric` | 422 | `metric` is none of the four |
| `bad_range` | 422 | `from` is after `to` |
| `unknown_org` | 422 | A platform caller names an unregistered org |
| `not_per_org` | 422 | A platform caller names an org for a core count |
| `usage_unavailable` | 503 | ClickHouse could not read the usage tables |

`org_not_granted` applies whether or not the org is registered. `not_per_org` applies to `cores_deployed` and `node_cores`.

Events per second over more than one tenant id (several orgs, or an org that declares several) is the busiest minute of their sum. The minute table keeps 7 days, so days older than that have no entry.

The CLI generates `dfe usage get` for `/usage` and `dfe usage overview list` for `/usage/overview`. The Observe "Overview" dashboard (`src/dfe_engine/hyperdx/dashboards/dfe-overview.json`) reads the same rollup for the whole deployment, without going through the API.

## Repository (UI preferences + small objects)

A scope-aligned small-object store for the UI: preferences (light/dark
mode), JSON docs, and small files. Scopes: `system` / `org` / `group` /
`user`. Backed by an engine-only ClickHouse table - never queried directly
by the UI.

### Preferences (the fast path)

Preferences live in four layers: system, org, group and user.

| Path | Method | Purpose |
|---|---|---|
| `/repository/preferences` | GET, PATCH | Read the merged preferences, patch the user layer |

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

An object value is capped at 1 MiB (see [Size caps](#size-caps)).

| Path | Method | Purpose |
|---|---|---|
| `/repository/objects/{scope}/{scope_id}/{namespace}` | GET | List object metadata |
| `/repository/objects/{scope}/{scope_id}/{namespace}/{key}` | GET, PUT, DELETE | Read, store or delete one object |

- The list gives each object's key, content_type, size, updated_by, updated_at and etag.
- GET on one object returns the raw bytes with the stored `Content-Type` and `ETag` headers.
- PUT stores the raw body. The `Content-Type` header is kept and the default is `application/octet-stream`.
- DELETE answers 204, or 404 if the object is absent.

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

An environment variable sets each limit.

| What | Limit | Over-limit response |
|---|---|---|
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
