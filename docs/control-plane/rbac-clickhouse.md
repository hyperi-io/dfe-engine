# ClickHouse data RBAC and tenant isolation

How the engine fences each ClickHouse identity: a tier for limits and a tenant for rows. The second half is section 5 of [rbac.md](rbac.md), kept under that number so section references resolve.

## ClickHouse data RBAC: a tier and a tenant per identity

`src/dfe_engine/governance/ch/`. dfe-hyperdx's app layer cannot contain a bad query but ClickHouse quotas and limits can so every ClickHouse identity holds a tier and, for an org, a tenant.

Each RBAC group that gets a ClickHouse user binds to one, holding a tier role. An org-tied user also holds the tenant role and a pinned tenant setting. A platform group's user holds the tier alone and reads every org. A group that claims no org and holds no platform role gets no user.

The tier is the group's `ch_tier`, set through the groups API with `system:write`, and `analyst_tier_2` where empty. [Direct SQL](../data-plane/query-api.md#direct-sql) runs as this user.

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
  accTitle: L4 Detail -- ClickHouse identity
  accDescr: An RBAC group binds to one ClickHouse user. The user holds a tier role. An org-tied user also holds the tenant role and a read-only SQL_current_tenant_id setting that the tenant row policies read, and a platform user holds the tier alone.

  group["<b>RBAC group</b>"]

  user["<b>ClickHouse user</b>"]

  tier["<b>Tier role</b><br/><span>grants, profile, quota</span>"]
  tenant["<b>Tenant role</b><br/><span>row policies</span>"]
  setting["<b>SQL_current_tenant_id</b><br/><span>read-only</span>"]

  group -->|binds| user
  user -->|tier| tier
  user -.->|org only| tenant
  user -.->|org only| setting
  class user,tier,tenant,setting store
  class group part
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
```

*Figure 1. L4 Detail -- ClickHouse identity.* Up: [L3 Components -- API server](../api-server.md).

A group binding ties an RBAC group's ClickHouse user to one tier and at most one org. A tier is grants, a settings profile and a quota (`dfe_<tier>_role`, `_profile`, `_quota`). An analyst tier's quota counts an organisation's user by its name. A group's user also holds `dfe_<tier>_client_key_role`, which moves it to `dfe_<tier>_client_key_quota`: the same limits, counted for each person who runs [direct SQL](../data-plane/query-api.md#direct-sql) through the group. The tenant axis is one shared role plus a restrictive row policy on each `_org_id` table, reading the caller's `SQL_current_tenant_id`, which an org-tied user holds read-only, so a `SETTINGS` override in a query is rejected.

The catalogue of tiers and service roles is data in dfe-schemas (`roles/clickhouse.yaml`), read from `DFE_ENGINE_SCHEMAS_DIR` when it holds a whole tree, as the schema phase reads it. `ChRbacReconciler` renders it into idempotent DDL and runs it. The deploy repo's `ch_tiers` and `ch_service_roles` classes store and version documents, and no reconcile reads them. The hunt runner connects as the `dfe_hunt_runner` service role, with grants and no quota (`src/dfe_engine/hunts/connect.py`), and the catalogue's `hunt_tier_*` tiers set per-query memory and time limits and an hourly quota for a group bound to one.

## 5. ClickHouse Tenant Isolation

### 5.1 Pinned Org Users, One Shared Policy Set

Every registered org gets a ClickHouse user for that org alone, and that user is what fences it in. The reconciler in `src/dfe_engine/governance/ch/` renders the whole model from the org registry and the tier catalogue. The role, setting and user names come from the dfe-schemas catalogue, not from engine code.

- One shared tenant role. Every org-pinned user holds it, and so does the role a hunt rule runs under ([below](#a-hunt-rule-runs-under-the-same-policies)). Nothing else does.
- One RESTRICTIVE row policy per table with an `_org_id` column, on that role. Its predicate is `has(splitByChar(',', getSetting('<tenant setting>')), _org_id)`.
- The tenant setting, pinned READONLY on each org user, listing that org's `_org_id` values. A `SETTINGS` clause in that user's query cannot override it: ClickHouse answers 452 (SETTING_CONSTRAINT_VIOLATION). The hunt runner's user has no pin, because each rule statement is sent with its own hunt's ids.

A platform identity does not hold the tenant role, so no policy targets it and it reads every row. RESTRICTIVE-only is deliberate. A PERMISSIVE policy would flip the table to default-deny for everyone. A holder of the tenant role with no pinned setting makes `getSetting` throw, so a bad grant fails closed.

A tenant-reachable table with no `_org_id` column gets a `USING 0` policy, so a tenant reads nothing from it. A materialized view and the inner table it stores in count as tables here, and so does a plain view with `SQL SECURITY DEFINER` or `NONE`. The tables come from `system.tables`, and `system.columns` says which of them have `_org_id`. After a rename of the tenant role, each policy names both roles until every holder of the old one has the new one, and the reconcile then drops the old role.

## What a reconcile changes

The tenant setting keeps its name while any ClickHouse user is pinned to it. With a new name in the schema tree, the reconcile and a deploy's fence only give each table without a policy a `USING 0` one, and the reconcile still drops the users of removed orgs and groups. Each remaining user still gets its current ids, roles and password, with the ids under the old name. A new org or group gets no user until the rename is settled. The error gives both names. Put the old name back, or drop the pinned users and reconcile to create them again.

Adding an org adds one pinned user. The policy set does not change.

Each reconcile replaces a pinned or group user's whole role set, so a group that loses `admin` loses `otel_reader` with it, and one that turns platform-wide loses the tenant role.

It replaces each tier, service and tenant role's privileges with the ones configured as well, so a grant dropped from a tier is revoked. Where ClickHouse turns the list down, the role is cleared and given each entry it accepts.

## A Hunt Rule Runs Under The Same Policies

A hunt's compiled statement names its orgs, and ClickHouse holds it to them as well. The statement runs under `dfe_hunt_rule_role` with `SQL_current_tenant_id` set to the hunt's tenant ids (`src/dfe_engine/hunts/org_fence.py`).

- The role holds the tenant role, `INSERT` on the data database and `SELECT` on each table that has its tenant policy, so ClickHouse refuses a rule on an unfenced one. A grant added to `dfe_hunt_runner_role` doesn't reach it. One made to the `dfe_hunt_runner` user does, as a lookup database's must.
- A hunt's save, the feeds pass, a pack install and an action each try to give a results table in the data database its tenant policy. The runner reads past detections out of that table under the role. Where that fails the hunt is still saved, and a later reconcile adds the policy.
- A rule's condition may hold no `SETTINGS` clause and may not name the tenant setting (`src/dfe_engine/hunts/rule_guard.py`). The count a capped rule takes and the cost preview are also sent with `readonly=1`.
- It is a non-default role of `dfe_hunt_runner`. The runner's bookkeeping keeps its default role and reads every org.
- A rule's query check, `_json` path check, preview and on-demand run go out as `dfe_hunt_runner` the same way. The two checks skip a table with no policy yet. A caller who may read every org is the exception: that read runs as the engine, with no policy.
- A hunt carrying a direct `query` is trusted SQL and doesn't run under the role.
- The reconcile grants the role with tenant isolation on or off. A runner that starts first waits for it. One connecting as a user of your own needs `GRANT dfe_hunt_rule_role TO <user>` and `ALTER USER <user> DEFAULT ROLE ALL EXCEPT dfe_hunt_rule_role`.

## 5.2 Who Reads As Whom

`GET /api/v1/hyperdx/connection` (`src/dfe_engine/api/v1/hyperdx.py`) picks the ClickHouse user a caller reads as.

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
  accTitle: L4 Detail -- Who reads as whom
  accDescr: A caller without query execute is refused. A caller with a platform grant reads as the platform reader, which sees every org. Any other caller that resolves to exactly one registered org reads as that org's pinned user, and the rest are refused with no_single_org.

  exec{"<b>query:execute?</b>"}
  forbid(["<b>403 forbidden</b>"])
  plat{"<b>Platform grant?</b>"}
  reader(["<b>Platform reader</b>"])
  one{"<b>Exactly one org?</b>"}
  pinned(["<b>Org's pinned user</b>"])
  nosingle(["<b>403 no_single_org</b>"])

  exec -->|yes| plat
  exec -.->|no| forbid
  plat -->|no| one
  plat -->|yes| reader
  one -->|yes| pinned
  one -.->|no| nosingle
  class reader,pinned store
  class exec,plat,one decision
  class forbid,nosingle error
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
```

*Figure 2. L4 Detail -- Who reads as whom. Platform reader and Org's pinned user are ClickHouse users, and the two 403 ends are refusals.* Up: [Control plane](README.md).

The platform reader holds no tenant role and reads every org. A pinned user holds the tenant role and its org's pinned setting. Both refusals fail closed.

`platform_grants` (`src/dfe_engine/auth/models.py`) is the one filter for "every org". The ClickHouse group bindings, the sampler, the dfe-hyperdx connection read, the fork's role claim and JIT team assignment all go through it. A role bound at an org's scope covers that org alone. A role marked `scoped` in `roles.yaml` is held to its holder's orgs wherever it is bound. A role `roles.yaml` does not declare unfences nothing, and `org_viewer` and `org_admin` never unfence anyone.

`authorize()` holds the same roles to those orgs. A system grant of a scoped role or `org_viewer` answers yes at an org's scope, or at a group that org owns, only when its group names the org by name or tenant id. It answers no at any other org, at a system-wide group and at another user's scope. Its system-scope check still passes, because the handler holds what it reads there to those orgs.

These routes take a platform role instead, since no handler holds their rows to an org: API keys, SCIM, the account git-status and attribute reads, the group attribute reads, the alert destination reads, the hunt list, get and executions, and the query cost leaderboard. A built-in `org_viewer` keeps the reads its role grants.

Group bindings (`src/dfe_engine/governance/ch/bindings.py`) follow the same rule. An org-scoped group binds to its org's pinned user whatever roles it holds. A system group holding a platform role reads unrestricted, and an `admin` or `infra_admin` group reads the otel database as well.

A group's claimed org markers resolve to a registered org by name or, failing that, by the one org that declares the marker as a tenant id (`orgs/tenant_scope.py::resolve_orgs`). A marker no org declares, or a tenant id two orgs both declare, resolves to none, so the group gets no ClickHouse user at all -- the alternative is an unrestricted one. While an org file doesn't load, a user the group already has can stay ([section 6.1](rbac-orgs.md#61-org-registry)).
