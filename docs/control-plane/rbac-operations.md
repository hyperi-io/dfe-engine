# RBAC audit, settings, modules and edge cases

This page is sections 8 to 15 of [rbac.md](rbac.md), kept under those numbers so section references resolve.

## 8. Argo CD Permissions

Roles hold `argo:{resource}:{action}` permissions in `roles.yaml`, and the scope catalogue publishes the `argo:` prefix (`src/dfe_engine/auth/rbac_scopes`). The engine does not export them: it writes no `argocd-rbac-cm` policy and no AppProject roles.

## 9. Audit Logging

Logins, denied authorisation decisions and admin changes are logged for compliance (SOC 2, GDPR) via structured OTel log events (`scalo.logger`). An allowed decision is not logged.

| Event | Log key | Level |
|---|---|---|
| Login success | `auth.login.success` | info |
| Login denied | `auth.login.denied` | warning |
| Break-glass login | `auth.breakglass.login` | warning |
| Admin made by a recovery session | `auth.recovery.admin` | warning |
| Recovery session ended after its admin | `auth.recovery.session_end` | warning |
| Recovery-token sign-in | `auth.recovery_token.login` | warning |
| Recovery token set issued | `auth.recovery_token.issued` | warning |
| Permission denied | `auth.permission.denied` | warning |
| Account change | `auth.account.{change}` | info |
| Group change | `auth.group.{change}` | info |
| API key change | `auth.api_key.{change}` | info |
| Role change | `auth.role.{change}` | info |
| JIT provisioning | `auth.jit.{event}` | info / warning |
| Org change | `org.{change}` | info |
| Resource change | `resource.{type}.{change}` | info |

- Account `{change}`: `created`, `updated`, `deleted`, `password_reset`, `password_changed` (by the account's owner), `attributes_updated`, `sensitive_attributes_updated`, a password rotation, ending sessions, retiring the bootstrap admin.
- Group `{change}`: `created`, `updated`, `deleted`, `member_added`, `member_removed`, `attributes_updated`, `sensitive_attributes_updated`.
- API key `{change}`: `created`, `updated` (an org delete or create took the org's groups off the key, named in `details.removed`), `revoked`.
- Role `{change}`: `created`, `updated`, `deleted`.
- JIT `{event}`: account created, groups updated, login refused, team assigned, dfe-hyperdx invite, failure.
- Resource `{type}`: OIDC providers, sources, fieldmaps and other config resources.

A bearer token the engine turns down emits `auth.login.denied` with `login_method: jwt`, the verifier's error class as `reason`, and the `reference` its 401 answer names. The verifier's text goes to a `bearer token refused` line at most once a minute, the next one naming how many it held back, and `api_bearer_tokens_refused_total{reason}` counts every refusal.

Every account, group, API key and role write through `/api/v1/auth` emits one event naming the actor (`admin_id`), the change and the target. Its `details` hold the roles, groups, members or permissions the write set, and the names of contact fields changed, never their values. No event holds a password, a hash, an attribute value or an API key's secret half.

Events flow through the OTel pipeline -> JSON -> ClickHouse -> Observe.
No custom ClickHouse audit table -- standard OTel log ingestion is used.

## 10. AuthContext Model

```python
class AuthContext(BaseModel):
    org_id: str = ""  # The account's or API key's org, empty when bound to none
    user_id: str  # Required unique identifier
    email: str | None = None  # From the OIDC/JWT claim
    roles: list[str]  # Resolved DFE roles
    grants: list[ScopedGrant] = []  # Roles with the scope each was bound at
    groups: list[str] = []  # OIDC or local groups
    org_ids: list[str] = []  # For customer-scoped roles
    connection_id: str = ""  # Resolved CH connection name
    request_id: str | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    session_marker: str | None = (
        None  # The account record a local login checked, carried by the token it mints
    )
```

Permissions are resolved at authorisation time from roles -- never stored on
the context.

## 11. Settings

```python
class AuthSettings(BaseModel):
    enabled: bool = True  # Off needs a dev DFE_ENGINE_ENV, else the engine refuses to start
    auth_dir: str = ""  # Path to config/auth/, OIDC providers in its oidc-providers/
    trust_proxy_auth_headers: bool = False  # Read the X-Oidc-* headers (Path 1)
    oidc_group_sync_enabled: bool = True  # Background sync of api-mode providers
    oidc_group_sync_tick_seconds: int = 60  # How often the sync checks which providers are due
    oidc_login_directory_deadline_seconds: float = (
        10.0  # Longest a login waits on the directory group lookup
    )
    proxy_provider: str = "oidc"  # Provider name the header path stamps on accounts it provisions
    source_provider_bindings: dict[str, str] = {}  # e.g. {"scim": "entra"}
    api_key_default_ttl_days: int = 90  # 0 = keys created without expires_at never expire
    local: LocalAuthSettings  # The seeded admin and break-glass accounts
    login_throttle: LoginThrottleSettings  # Failed sign-in throttling
```

Environment variables: `DFE_ENGINE_AUTH_ENABLED`, `DFE_ENGINE_AUTH_DIR`,
`DFE_ENGINE_AUTH_TRUST_PROXY_AUTH_HEADERS`, `DFE_ENGINE_AUTH_PROXY_PROVIDER`,
`DFE_ENGINE_AUTH_SOURCE_PROVIDER_BINDINGS` (a JSON object),
`DFE_ENGINE_AUTH_API_KEY_DEFAULT_TTL_DAYS`, `DFE_ENGINE_AUTH_OIDC_GROUP_SYNC_ENABLED`,
`DFE_ENGINE_AUTH_OIDC_GROUP_SYNC_TICK_SECONDS`,
`DFE_ENGINE_AUTH_OIDC_LOGIN_DIRECTORY_DEADLINE_SECONDS`, with `DFE_ENGINE_AUTH_LOCAL_*` and `DFE_ENGINE_AUTH_LOGIN_THROTTLE_*` for the two nested blocks (`src/dfe_engine/settings.py`). OIDC provider files always live in the
auth directory's `oidc-providers/`.

A login with a directory lookup still running at the deadline is handled as a directory that did not answer: it keeps the groups the token holds, else the account's stored groups, and logs the timeout once with the elapsed time.

## 12. Module Map

The auth package holds authorisation, roles and the stores, and its oidc package the provider registry, sync and adapters.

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
  accTitle: L4 Detail -- Auth modules
  accDescr: The auth package holds the authorisation engine, roles, and the account and group stores. Its oidc package holds the provider registry, the group sync and the adapters. The API dependencies, the ClickHouse RBAC reconciler and the org registry sit outside it.

  subgraph auth["auth/"]
    direction TB
    engine["<b>engine.py</b>"]
    roles_mod["<b>roles.py</b>"]
    accounts["<b>accounts.py</b>"]
    groups["<b>groups.py</b>"]
    engine ~~~ roles_mod ~~~ accounts ~~~ groups
  end

  subgraph oidc["auth/oidc/"]
    direction TB
    oidc_reg["<b>registry.py</b>"]
    oidc_sync["<b>sync.py</b>"]
    adapters["<b>adapters/</b>"]
    oidc_reg ~~~ oidc_sync ~~~ adapters
  end

  subgraph outside["Outside auth/"]
    direction TB
    deps["<b>api/deps.py</b>"]
    chrbac["<b>governance/ch/</b>"]
    orgreg["<b>orgs/registry.py</b>"]
    deps ~~~ chrbac ~~~ orgreg
  end

  auth ~~~ oidc ~~~ outside
  class engine,roles_mod,accounts,groups,oidc_reg,oidc_sync,adapters,deps,chrbac,orgreg part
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
  style auth fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style oidc fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style outside fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Auth modules.* Up: [Control plane](README.md).

Paths are under `src/dfe_engine/`:

| Module | Holds |
|---|---|
| `auth/engine.py` | `authorize()` |
| `auth/models.py` | `AuthContext`, `AuthzResult`, `ScopedGrant` |
| `auth/roles.py` | `RoleConfig`, `permission_matches()` |
| `auth/accounts.py`, `groups.py`, `api_keys.py` | `AccountStore`, `GroupStore`, `APIKeyStore` |
| `auth/local_provider.py` | `LocalAuthProvider` |
| `auth/bootstrap.py` | `bootstrap_auth()`, default groups, seeded accounts |
| `auth/audit.py` | The `audit_*()` event functions |
| `auth/resources/roles.yaml` | The 10 built-in roles |
| `auth/oidc/` | `OIDCProviderRegistry`, `sync_provider()` |
| `api/deps.py` | `get_current_user()`, `require_action()` |
| `api/v1/auth.py`, `api/app.py` | Login, refresh and `me`, and the lifespan bootstrap |
| `governance/ch/reconciler.py` | Tenant role, row policies, pinned org users |
| `orgs/registry.py` | `OrgRegistry` |
| `hyperdx/client.py` | `HyperDXClient` |

`auth/models.py` holds `platform_grants()`. The `auth/oidc/` package holds `OIDCProvider`, `GroupInfo` and the `generic`, `google`, `entra` and `okta` adapters.

## 13. Edge Cases

- Multi-role user: a platform grant with `query:execute` reads as the platform user. Otherwise the caller must resolve to exactly one org, or gets `403 no_single_org` ([section 5.2](rbac-clickhouse.md#52-who-reads-as-whom)).
- dfe-hyperdx unavailable: non-fatal. Org CRUD succeeds. Sync retried in background.
- ClickHouse unavailable: a pod that has been ready stays ready, so sign-in and settings keep working. A pod that has not yet reached ClickHouse stays NotReady. The CH RBAC reconcile retries in the background ([section 6.2](rbac-orgs.md#62-org-creation-flow)).
- Unknown OIDC group: no linked group with a role so the sign-in is turned down with `401 no_role_granted` and no account is created ([section 2.1](rbac-sign-in.md#21-identity-resolution-chain)).
- OIDC adapter failure: a login keeps the token's groups, else the account's stored ones and a refusal reads as no directory groups. A failed sync listing raises and changes no group ([section 4.3](rbac-oidc-providers.md#43-adapter-implementations)).
- Default password in use: a dev `DFE_ENGINE_ENV` gets a warning at startup and `default_credentials: true` on setup-status. Any other `DFE_ENGINE_ENV`: the engine will not start ([section 3.5](rbac-first-login.md#35-first-login-the-two-seeded-accounts)).

## 14. Non-Goals

- Per-metric RBAC granularity (access is per-service, not per-metric)
- Per-setting RBAC granularity (access is per-service config, not per-key)
- dfe-hyperdx per-user RBAC (solved at dfe-engine layer via teams)
- Dynamic K8s service discovery (future enhancement)
- Envoy Gateway SecurityPolicy CRD generation (managed by dfe-infra)
- ClickHouse cluster provisioning (managed by dfe-infra)
- Role hierarchy / inheritance (flat roles sufficient for the 10-role set)

## 15. References

- [ClickHouse Custom Settings + Row Policy (Highlight)](https://www.highlight.io/blog/row-level-security)
- [API Key Prefix Pattern (seamapi/prefixed-api-key)](https://github.com/seamapi/prefixed-api-key)
- [Multi-Tenant RBAC Design (WorkOS)](https://workos.com/blog/how-to-design-multi-tenant-rbac-saas)
- [Envoy Gateway OIDC SecurityPolicy](https://gateway.envoyproxy.io/docs/tasks/security/oidc/)
