# RBAC, Multi-Tenant ClickHouse, and Auth Architecture

**Scope:** Auth, granular RBAC, multi-tenant CH with row-level security, OIDC group sync, dfe-hyperdx integration, Argo CD RBAC export

## 1. Auth Flow

### 1.1 Four Authentication Paths

`get_current_user()` (`src/dfe_engine/api/deps.py`) tries the credentials in a fixed order and stops at the first one present.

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
  accTitle: L4 Detail -- Four authentication paths
  accDescr: A request is checked for trusted OIDC headers, then an API key, then a bearer token. Each resolves its groups to roles in the AuthContext. A request with none gets the root context when auth is off in a dev environment, and a 401 otherwise.

  which{"<b>Which credential?</b>"}

  hdr["<b>Header identity</b>"]
  key["<b>Key verify</b><br/><span>SHA-384</span>"]
  tok["<b>Token verify</b><br/><span>bind account</span>"]
  root(["<b>Root AuthContext</b><br/><span>admin</span>"])
  reject(["<b>401</b>"])

  resolve(["<b>AuthContext</b><br/><span>groups to roles</span>"])

  which -->|headers| hdr
  which -->|key| key
  which -->|bearer| tok
  which -->|auth off| root
  which -.->|none| reject
  hdr --> resolve
  key --> resolve
  tok --> resolve
  class which decision
  class reject error
  class hdr,key,tok,root,resolve part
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

*Figure 1. L4 Detail -- Four authentication paths. The arrow labelled none is the refusal, and `auth off` needs a dev `DFE_ENGINE_ENV`.* Up: [Control plane](README.md).

A bearer token is verified for its signature (ES384 by default), issuer and expiry, and its `sub` binds an account. A disabled or blocked account answers 401, and the token's claims are ignored. A key or a header identity resolves its groups through the `GroupStore` the same way.

The four paths, what each is for and how long its credential lasts:

| Path | Use case | Lifetime |
|---|---|---|
| OIDC headers | Fallback, off by default | Session cookie (proxy managed) |
| API key | CI/CD, Terraform, scripts | `expires_at` or the default TTL |
| JWT Bearer | Console sessions, standalone, dev | `api.jwt_expire_minutes` |
| Disabled | Dev/test | - |

What sits behind each row:

- OIDC headers suit an engine an OIDC proxy fronts, with no other way in. The credential is held at the IdP (Entra, Google, etc.).
- An API key is stored in `config/auth/api-keys/*.yaml` (SHA-384 hash). It lasts until `expires_at` if set, else `auth.api_key_default_ttl_days` from creation (default 90, `0` for no expiry). Revoke it by deleting the file.
- A JWT Bearer token is issued by `POST /api/v1/auth/login`, the OIDC login callback and `POST /api/v1/auth/refresh`. It lasts `api.jwt_expire_minutes` (`DFE_ENGINE_API_JWT_EXPIRE_MINUTES`, default 60).
- Disabled auth has no credential and no lifetime.

A JWT holds identity, not authority. Its `org_id`, `roles`, `groups` and `org_ids` claims grant nothing: every request re-resolves them from the account the `sub` binds to, so a role or org taken away is gone from the next request.

A session's `org_id` is its account's `org`, set by `POST` or `PUT /api/v1/auth/accounts`, or its API key's `org`, set by `POST /api/v1/auth/api-keys` (`422 unknown_org` for an unregistered org), and empty for one bound to none. A view taking `org_id` runs when the session's groups grant that org or it reads every org, else `403 no_org` or `403 org_not_granted`. A `sub` that binds no account holds nothing -- an API-key subject, a deleted account -- and with auth enabled `POST /api/v1/auth/refresh` answers 401 for it, since each refresh issues a later expiry.

OIDC headers a proxy injects, read when `auth.trust_proxy_auth_headers` (`DFE_ENGINE_AUTH_TRUST_PROXY_AUTH_HEADERS`) is true. dfe-infra's gateway sets them with its opt-in `jwtAuthn`, and Envoy Gateway cannot map the array `groups` claim, so `X-Oidc-Groups` does not arrive from it:

| Header | Content |
|---|---|
| `X-Oidc-Subject` | User email or unique ID |
| `X-Oidc-Email` | User email, optional |
| `X-Oidc-Groups` | Comma-separated OIDC group identifiers |

## 1.2 Deployment Modes

Local auth is **always available**. OIDC headers are additive -- checked
first when present and `auth.trust_proxy_auth_headers` is true, but JWT and
API key paths remain active. With the flag off (the default) the engine ignores
the headers and falls through to API key and JWT.

The four modes, the setting that selects each and where it is used:

| Mode | Setting | Use case |
|---|---|---|
| Dev/test | `auth.enabled=false` with a dev `DFE_ENGINE_ENV` | Local development |
| Standalone | `auth.enabled=true` (the default) | Docker, no external IdP |
| Production | `auth.enabled=true` + an OIDC provider | Kubernetes |
| Proxy headers (fallback) | `auth.enabled=true` + `auth.trust_proxy_auth_headers=true` | An engine an OIDC proxy fronts, with no other way in |

What each mode activates:

- Dev/test: requests with no credential get root admin context. Any other `DFE_ENGINE_ENV` will not start.
- Standalone: JWT Bearer + API keys + local accounts.
- Production: the engine is the OIDC relying party (`/api/v1/auth/oidc/{provider}/login`) and mints the session JWT, plus API keys and local accounts.
- Proxy headers (fallback): OIDC headers (precedence) + JWT + API keys.

## 1.3 OIDC Header Trust Model

**Security precondition:** When `auth.trust_proxy_auth_headers` is on,
the proxy that sets the headers MUST be the one way to reach dfe-engine. Direct pod access MUST be
blocked by K8s NetworkPolicy. Without this, any client with pod access can
forge OIDC headers and impersonate any user.

## Where the rest lives

The numbered sections keep their numbers on the page that now holds them. The sections and their pages:

| Sections | Page |
|---|---|
| 1.1 to 1.3 | This page |
| 1.4 to 1.7, 3 | [rbac-stores.md](rbac-stores.md) |
| 2 | [rbac-roles.md](rbac-roles.md) |
| 2.1 | [rbac-sign-in.md](rbac-sign-in.md) |
| 3.5 | [rbac-first-login.md](rbac-first-login.md) |
| 4 | [rbac-oidc-providers.md](rbac-oidc-providers.md) |
| 4.4 | [rbac-groups.md](rbac-groups.md) |
| 5, ClickHouse tiers | [rbac-clickhouse.md](rbac-clickhouse.md) |
| 5.3 | [rbac-engine-reads.md](rbac-engine-reads.md) |
| 6, 7 | [rbac-orgs.md](rbac-orgs.md) |
| 8 to 15 | [rbac-operations.md](rbac-operations.md) |
