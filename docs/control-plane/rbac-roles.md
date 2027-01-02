# RBAC data model: roles, permissions and authorization

This page is section 2 of [rbac.md](rbac.md), kept under that number so section references resolve.

## 2. RBAC Data Model

### 2.2 Role Definitions

The built-in roles ship in `src/dfe_engine/auth/resources/roles.yaml`. On first
boot the engine copies that file to `rbac/roles.yaml` beside the auth directory
and loads roles from the copy. Custom roles are added to it through
`/api/v1/auth/roles`.

The API turns down edits to a built-in role, and every boot rewrites each built-in role in the copy to the package's definition. A built-in grant changed in a later engine release therefore reaches an existing deployment with its next restart. Custom roles are left as they are, and a hand edit to a built-in role does not survive a boot.

The 10 built-in roles form a flat set with no inheritance, split across the two planes of [rbac-vocabulary.md](rbac-vocabulary.md).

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
  accTitle: L4 Detail -- Built-in roles
  accDescr: Seven built-in roles grant control-plane actions. Five can change things, admin, infra_admin, data_analyst, dfe_operator and ingest_admin, and two are read-only, infra_viewer and data_analyst_viewer. Three grant data-plane reads, data_viewer and the two org-bound roles, org_viewer and org_admin.

  subgraph ctrl["Control plane"]
    direction LR
    subgraph chg["Can change"]
      direction LR
      admin["<b>admin</b>"]
      infra_admin["<b>infra_admin</b>"]
      data_analyst["<b>data_analyst</b>"]
      dfe_operator["<b>dfe_operator</b>"]
      ingest_admin["<b>ingest_admin</b>"]
      admin ~~~ infra_admin
      data_analyst ~~~ dfe_operator
      ingest_admin
    end
    subgraph ro["Read-only"]
      direction LR
      infra_viewer["<b>infra_viewer</b>"]
      data_analyst_viewer["<b>data_analyst_viewer</b>"]
      infra_viewer ~~~ data_analyst_viewer
    end
  end

  subgraph dataplane["Data plane"]
    direction TB
    data_viewer["<b>data_viewer</b>"]
    org_viewer["<b>org_viewer</b>"]
    org_admin["<b>org_admin</b>"]
    data_viewer ~~~ org_viewer ~~~ org_admin
  end

  ctrl ~~~ dataplane
  class admin,infra_admin,infra_viewer,data_analyst,data_analyst_viewer,dfe_operator,ingest_admin,data_viewer,org_viewer,org_admin part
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
  style ctrl fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style chg fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style ro fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style dataplane fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Built-in roles. `org_viewer` is the one role marked scoped, and `org_admin` binds at an org's scope only.* Up: [Control plane](README.md).

[rbac-vocabulary.md](rbac-vocabulary.md) says what each role is for, and `src/dfe_engine/auth/resources/roles.yaml` lists the permissions each grants.

A role write grants what its caller holds and nothing more. Creating a role, or changing what one grants, needs every permission it lists through the caller's system-scope grants, where a pattern covers another when it matches everything that one does (`config:*` covers `config:read`). An unscoped role reads every org once bound at system scope, so it needs those permissions through roles that themselves read every org. Handing a role to a group, an account or an API key follows the same rule at the group's scope, `role:write` adds nothing to it, and a role `roles.yaml` does not declare needs `*`.

`source:write` reaches every credential the fetcher can. A fetcher source names its credential as a reference (`env:`, `file:`, `vault:`), and the fetcher resolves it with its own privileges and sends it to the host the source names. So grant `source:write` (`data_analyst`, `ingest_admin`) only to people trusted with the fetcher's credentials. dfe-infra's [threat model](https://github.com/hyperi-io/dfe-infra/blob/main/docs/threat-model.md) records this as an accepted risk.

`query:direct` is matched only by its own name or a bare `*`, never by `query:*`, so `admin` alone among the built-in roles holds it.

A `scoped` role grants `...:read` patterns, `query:direct` and `query:execute` and nothing else, as at system scope it passes every org-scope check. Anything else fails the roles file's load, and the roles API answers 422.

## 2.2.1 Org administrators

`org_admin` administers one org's accounts and identity providers and holds an org viewer's reads. Each org carries two groups, `<org>-admins` for `org_admin` and `<org>-viewers` for `org_viewer`, created with the org.

The role binds only at an org's scope. Bound at system scope it grants nothing and a system group that lists it is refused with `422 org_admin_org_only`. Like `org_viewer`, it never unfences anyone.

An org's identity providers carry its name in `org`. The create, list, get, update, delete, `{name}/test` and `{name}/verify-login` routes take `oidc:read`, `oidc:write` or `oidc:delete` at system scope or at one of the caller's orgs. `{name}/sync` takes `oidc:write` at system scope only.

A write that leaves an org with no usable admin answers `409 last_org_admin` and so does deleting a provider that every one of the org's admins signs in through. A caller acting across every org is exempt.

## 2.3 Permission Taxonomy

The routes enforce more domains than this table lists (accounts, groups, API keys, roles, OIDC providers, governance, and others). The full catalogue is `src/dfe_engine/auth/rbac_scopes/scope_constants.py`.

| Domain | Actions |
|---|---|
| `hunt` | `read`, `write`, `delete`, `execute`, `*` |
| `query` | `read`, `execute`, `write`, `direct`, `*` |
| `source` | `read`, `write`, `delete`, `deploy`, `*` |
| `fieldmap` | `read`, `write`, `delete`, `*` |
| `alert` | `read`, `write`, `delete`, `*` |
| `schema` | `read`, `write`, `delete`, `*` |
| `dashboard` | `read`, `*` |
| `config` | `read`, `write`, `*` |
| `transform` | `compile`, `test`, `*` |
| `service` | `read`, `write`, `delete`, `validate`, per-service actions |
| `helm` | `compile`, `execute_ddl`, `create_topics`, `*` |
| `deployment` | `read`, `write`, `*` |
| `org` | `read`, `write`, `*` |
| `usage` | `read` |
| `packs` | `read`, `write`, `*` |
| `argo` | `{resource}:{action}` (open-ended) |

`query:write` saves searches and dashboards in Observe ([section 7.2](rbac-orgs.md#72-teams-and-connections)). The per-service actions of `service` are `config:read`, `config:write`, `metrics:read` and `*`. Only `service` is scoped by service: its `config` and `metrics` actions take the form `service:{name}:{action}`.

The usage scope:

`usage:read` opens `GET /api/v1/usage` and `GET /api/v1/usage/overview` ([ui-api-guide.md](ui-api-guide.md#usage-apiv1usage)). Five built-in roles hold it: `infra_admin`, `infra_viewer`, `dfe_operator`, `org_admin` and `org_viewer`. `admin` holds it through `*`. A changed built-in grant reaches an existing deployment at its next restart, see [2.2](#22-role-definitions).

A grant at system scope or at an org's scope opens both routes. A holder with a grant that reads every org sees the whole deployment and may name any org. Any other holder is held to the orgs it holds that grant `usage:read`. `org_viewer` is scoped, so it is always held. The reads are described in [rbac-engine-reads.md](rbac-engine-reads.md#usage-reads).

The packs scopes:

`packs:read` lists the [packs](packs.md) and `packs:write` plans, installs, updates and removes them. `packs:write` works at system scope alone. `org_admin` has `packs:read`, which shows it the packs installed for its orgs and nothing else. `admin` holds both through `*`.

## 2.4 Wildcard Permission Matching

```python
def permission_matches(permission: str, action: str) -> bool:
```

| Pattern | Matches | Does NOT match |
|---|---|---|
| `*` | Everything | -- |
| `config:*` | `config:read`, `config:write`, `config:read:sub` | `hunt:read` |
| `service:*:config:*` | `service:loader:config:read` | `service:loader:metrics:read` |
| `service:*:config:read` | `service:loader:config:read` | `service:loader:config:write` |

- `*` alone matches ANY action regardless of segment count
- Trailing `*` matches any remaining segments
- Mid-position `*` matches exactly one segment

## 2.5 Authorization Engine

```python
# engine.py
def authorize(
    auth: AuthContext | None,
    action: str,
    resource: str = "",
    *,
    scope: Scope | None = None,
    enabled: bool = True,
    role_config: RoleConfig | None = None,
) -> AuthzResult:
```

Decision order:

1. `enabled=False` -> allow (dev/test)
2. `auth=None` -> root mode, allow
3. For each of the caller's scoped grants (`auth.grants`, else `auth.roles` as system grants): allow when the grant's scope covers the requested scope and its role's permissions match the action. `scope=None` is a system-scope check
4. Return `AuthzResult(allowed, reason)`

## 2.6 RBAC Enforcement in API

```python
# api/deps.py
@router.post("/sources")
async def create_source(
    user: CurrentUser,
    _auth: None = Depends(require_action("source:write")),
): ...
```

`require_action(action)` calls `authorize()` and raises `AuthorizationError` on denial,
which the error handler converts to HTTP 403.
