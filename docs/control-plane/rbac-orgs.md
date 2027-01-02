# Org lifecycle and the dfe-hyperdx integration

This page is sections 6 and 7 of [rbac.md](rbac.md), kept under those numbers so section references resolve.

## 6. Org Lifecycle

### 6.1 Org Registry

YAML-backed CRUD via `OrgRegistry`, one file per org in `orgs/` under `DFE_CONFIG_DIR` (`src/dfe_engine/api/app.py`).

An org file that doesn't load leaves its org out, and the engine logs one error naming the file. A file lacking any of `display_name`, `org_ids`, `enabled`, `created_at` or `updated_at` doesn't load. The other orgs work and readiness is unchanged. Until the file is fixed:

- The org's accounts and API keys are rejected with `401 org_unreadable`.
- Every ingest credential naming the org loses its token on the receiver, and the listeners it lists stay closed.
- A group claiming an org that can't be told gets no new ClickHouse user. One it has stays as it is, password included, only while that user is pinned to an unreadable org the group claims alone, or to tenant ids of the one readable org its claims name. Otherwise the user is dropped, unless a platform role makes it unrestricted. HyperDX gives no connection to a caller held to such an org.
- A write or delete that needs the file answers `503` naming it, and changes nothing. That includes creating an org, or changing another org's `org_ids`, where the file may hold the name or a tenant id asked for. An empty or cut-short file may hold any.
- The boot seed creates no org.

Org files declaring one tenant id are treated the same way, every one of them, because their rows can't be told apart, except that their ClickHouse users and those of their groups are dropped with their passwords, bar an org's own password. One error names them, and the fix is in the files.

## 6.2 Org Creation Flow

`POST /api/v1/orgs` stores the org's tenant ids in its hunts, creates the org and its `<org>-admins` and `<org>-viewers` groups, then reconciles ClickHouse RBAC and asks dfe-hyperdx for a team (`src/dfe_engine/api/v1/orgs.py`, `src/dfe_engine/orgs/lifecycle.py`).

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
    accTitle: L4 Detail -- Org creation
    accDescr: The orgs API stores the org's tenant ids in every hunt naming it, then creates the org in the registry and its two org groups. The registry's change requests a ClickHouse RBAC reconcile, and the API asks dfe-hyperdx for its team, where a failure is logged and the org stands.
    participant API as API
    participant Hunts as Hunts
    participant Groups as Groups
    participant OR as Registry
    participant CH as CH RBAC
    participant HDX as HyperDX
    API->>Hunts: Store tenant ids
    Hunts-->>API: Committed or PR
    API->>OR: create org
    OR-->>API: Org
    API->>Groups: Create two groups
    OR->>CH: Reconcile request
    API->>HDX: get_team
    HDX-->>API: Team or none
```

*Figure 1. L4 Detail -- Org creation. Each reply is drawn back to the system that asked.* Up: [Control plane](README.md).

The team's ClickHouse connection is the fork's to create, from `GET /api/v1/hyperdx/connection`, and a dfe-hyperdx failure is logged and does not fail the request.

Creating an org doesn't create its ClickHouse user. The CH RBAC reconcile does, and it runs at engine startup, every hour, in the background after every org or group change, and on `POST /api/v1/governance/ch-rbac/reconcile` (the console's "Reconcile Clickhouse RBAC" drawer). Until one of those runs, the org's users get `503 org_unprovisioned` from `GET /api/v1/hyperdx/connection`. The row policies need no change for an added org.

A reconcile that raises, ClickHouse unreachable being the usual cause, is logged with the cause and run again in the background on a jittered back-off from 5 seconds up to 5 minutes, until one gets through. That includes the startup run, so a ClickHouse that comes up after the engine still gets every service user the dfe-schemas role catalogue mints without a restart. With tenant isolation off the service roles reconcile and nothing else, and they retry the same way. A successful `POST` stands a waiting retry down. Each retry adds 1 to `ch_rbac_reconcile_retries_total` (`reconcile`: `rbac` or `service_roles`), and every run counts on `ch_rbac_reconciles_total` (`reconcile`, `outcome`). The engine's other background reconciles report on the same metrics, each under its own `reconcile` value. None of it gates readiness.

`create` and `update` both turn down a name or tenant id that collides with another org's name or tenant ids -- `409 conflict` naming the other org -- because a shared marker would let their pinned ClickHouse users read each other's rows. An org keeping its name among its tenant ids is not a collision.

## 6.3 Hunts Follow Their Orgs

A hunt stores the tenant ids each of its customer orgs resolved to, because the hunt runner reads the deploy repo and the org registry is not in it. `POST /api/v1/orgs`, and `PUT` and `DELETE` on `/api/v1/orgs/{name}`, store the org's tenant ids afresh in every hunt naming it, as one deploy-repo commit, before the org itself is written. A hunt write that fails leaves the org as it was, so the same request can be sent again, and a `PUT` with nothing changed repairs a hunt holding stale ids.

- Delete: the hunt keeps the org's name and loses its ids, so it fails as `unknown_customers` and holds its watermark until someone edits it.
- Bound records: the delete removes the org's providers and accounts and revokes its API keys, takes `<org>-admins` and `<org>-viewers` off every other key, then drops both groups and their ClickHouse passwords, with the org's own. A key that named no other group is revoked, and provider ids come off keys as names do. A group written by hand for the org is the operator's to remove.
- Saved objects: the delete also clears what `/repository` holds under the org's name, its tenant ids and its two groups. An object `PUT` answers `404` when the org behind it is being deleted, or is replaced while the write runs. Deleting a group or an account clears its own, and an org update clears what was saved under a tenant id it drops, unless another org holds that id. While ClickHouse can't be reached the change still succeeds and stays marked, and the engine finishes it once ClickHouse answers. Until then a create, update or first sign-in that takes the name or one of the ids answers `503`. No org's saved objects are cleared while any org file doesn't load, and a delete whose ClickHouse password stays is held the same way. A mark that can't be read holds the account, group or organisation its file is named for, and the server log names it. While an organisation's mark can't be read, no organisation takes a tenant id its record doesn't already hold, so a create answers `503`. Fix the file. Removing it instead leaves what the `repository` table of the data database holds under the deleted name and ids, so clear those rows first: no route clears a whole scope.
## 6.4 Creating, Renaming And Review

- A create removes whatever an earlier org of the name left, its ingest tokens included. The boot seed writes a missing org back with what is stored under its name and logs one warning with the counts. Where an unfinished delete held the seeded org's name or a tenant id, the seed first removes what it left, and creates nothing while it can't.
- A group file that doesn't load stops the delete or create with `503`. So does an API key, account, sign-in provider, ingest credential or pack record file, for any delete and for a create it may name. The key list and revoke answer `503` for any damaged key file.
- Rename: an org's name is its identity, so `PUT` cannot change it.
- Review: production with `DFE_ENGINE_GITOPS_MODE=team` puts the hunt change on one review branch, the org answer has the `X-DFE-Review-Required` header, and the runner keeps the old ids until it is merged.

Each hunt rewritten emits `resource.hunt.updated` naming the org.

## 7. dfe-hyperdx Integration

### 7.1 Strategy

- Connections: the fork asks `GET /api/v1/hyperdx/connection` with the user's token and seeds that one per-org credential on their team. The engine writes none of them
- Runtime: `HyperDXClient` calls the dfe-hyperdx internal API for the team and for per-DFE-source CRUD
- Failures: non-fatal and logged as warnings. An unreachable fork (no answer, or a 5xx) opens the client's circuit breaker, and a 4xx fails that one call and nothing else

### 7.2 Teams and Connections

- Team name: JIT picks it from the caller's grants (`src/dfe_engine/auth/jit.py`, `resolve_hyperdx_team`): `dfe-admin` for `admin` or `infra_admin` at system scope, `dfe-analysts` for `data_analyst` at system scope, else `customer-<org>` for the caller's first org, else none.
- Connection: a team's ClickHouse connection is whatever `GET /api/v1/hyperdx/connection` returned to the user with the token that seeded it ([section 5.2](rbac-clickhouse.md#52-who-reads-as-whom)): the platform reader, or that user's org's pinned user.
- Role: `GET /api/v1/auth/me` hands the fork `hyperdx_role` (`src/dfe_engine/auth/hyperdx_role.py`). `admin` goes to `admin` or `infra_admin` at system scope and may change what a whole team sees. `member` goes to anyone with roles that allow `query:write`, the dfe-hyperdx authoring permission, and may save searches and dashboards in the observe embed. Everyone else is `viewer`, and the fork turns it down on every write. So `admin` and `data_analyst` author, and the other shipped roles read.
