# RBAC credential storage and the account, group and API key stores

This page is sections 1.4 to 1.7 and 3 of [rbac.md](rbac.md), kept under those numbers so section references resolve.

## 1.4 Credential Storage Architecture

The auth files hold accounts, groups, keys and roles, and the secrets backend holds the signing key and ClickHouse passwords.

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
  accTitle: L4 Detail -- Credential storage
  accDescr: The auth files hold accounts, groups, API keys and the role definitions, and the engine reads them to verify passwords and keys and to resolve roles. The secrets backend holds the JWT signing key and the ClickHouse passwords.

  subgraph files["Auth files"]
    direction TB
    acc[("<b>accounts/</b>")]
    grp[("<b>groups/</b>")]
    keys[("<b>api-keys/</b>")]
    roles[("<b>rbac/roles.yaml</b>")]
  end

  sec[("<b>Secrets backend</b>")]

  api["<b>dfe-engine API</b>"]

  files -->|hashes, roles| api
  sec -->|keys, passwords| api
  class acc,grp,keys,roles,sec store
  class api control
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
  style files fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Credential storage.* Up: [Control plane](README.md).

The auth files are YAML and hold one-way hashes, so they are safe to commit. The secrets backend (a `.env`, a Kubernetes Secret, OpenBao or a cloud secrets manager) is never committed.

What goes where:

| Data | Where stored | Format | Safe to commit |
|---|---|---|---|
| Account names | `accounts/{name}.yaml` | Filename stem | Yes |
| Password hashes | `accounts/{name}.yaml` | `$2b$12$...` (bcrypt) | Yes (one-way) |
| API key short token | `api-keys/{name}.yaml` | Plaintext (8 hex chars) | Yes (lookup index) |
| API key long hash | `api-keys/{name}.yaml` | `sha384:{hex}` | Yes (one-way) |
| Full API key | Shown once at creation | `dfe_ak_{short}_{long}` | No (never stored) |
| JWT signing key | Secrets backend | ECDSA private key, PEM | No |
| OIDC login session cookie key | Env var | Random | No |
| CH connection passwords | Env var / K8s Secret | Plaintext | No |
| Role definitions | `rbac/roles.yaml` | Permission patterns | Yes |
| Group->role mapping | `groups/{name}.yaml` | Role list | Yes |

Four rows have detail a cell cannot hold:

- A legacy `sha256:` API key still verifies.
- The JWT signing key is in the secrets backend at `api.jwt_key_path` (default `jwt/signing-key`) and is minted on first boot when absent. P-384 is the curve for the default ES384.
- The OIDC login session cookie key is `DFE_ENGINE_API_SESSION_SECRET`, else `DFE_ENGINE_API_JWT_SECRET`. The key is random, and `DFE_ENGINE_API_JWT_SECRET` must be at least 32 bytes.
- Role definitions are in `rbac/roles.yaml` beside the auth directory, seeded from `src/dfe_engine/auth/resources/roles.yaml` on first boot.

Config directory layout:

```text
config/auth/
    accounts/           # One YAML per local user account
        admin.yaml
        analyst1.yaml
    groups/              # One YAML per group (group -> roles)
        dfe-admins.yaml
        soc-analysts.yaml
    api-keys/            # One YAML per API key
        ci-deploy.yaml
    oidc-providers/      # One YAML per OIDC provider (see 4.2)
```

Account filename = username. Group filename = group name. API key filename =
key name. The filename IS the identity -- never stored inside the YAML body
(avoids DirectoryConfigStore YAML 1.1 boolean coercion on values like `off`,
`yes`, `no`).

## 1.5 Password Verification

`AccountStore.verify_account_password()` (`src/dfe_engine/auth/accounts.py`) runs one bcrypt check on every path. A missing account, an empty password and an account with no usable hash are checked against a dummy hash and turned down, so the time an answer takes does not reveal whether a username exists.

## 1.6 API Key Format

A key reads `dfe_ak_<short>_<long>`, for example `dfe_ak_8a3f2c91_7f3b2c4d8e9a1b5f6c7d8e9f0a1b2c3d`.

| Part | Form | Stored as |
|---|---|---|
| Prefix `dfe_ak_` | Fixed | Not stored |
| Short token | 8 hex characters | Plaintext in the key file |
| Long token | 32 hex characters | A SHA-384 hash |

The prefix is fixed so GitHub and GitGuardian secret scanning can match it. The short token is the lookup index the UI shows. The long token is hashed with SHA-384, not bcrypt, because it is high-entropy random and bcrypt's slowness adds no security.

- The full key is shown **once** at creation and can never be read back.
- Expiry (`expires_at`, optional ISO-8601 stored as UTC) is enforced on every
  verify, so a lapsed key stops authenticating with no sweeper running. The
  file stays until revoked, and `list` reports `expired: true`. A key created
  through the API without one expires after `auth.api_key_default_ttl_days`
  (default 90, `0` for no expiry).
- Revocation: delete the key's YAML file or call the revoke API.

## 1.7 API Key Verification

`APIKeyStore.verify_detailed()` (`src/dfe_engine/auth/api_keys.py`) parses the key, finds the key file by its short token, hashes the long token with the key's stored algorithm (`sha384`, or `sha256` for a key made before SHA-384) and compares the two with `hmac.compare_digest`. The disabled and expired checks run after that comparison, so the reason a key is turned down cannot confirm a key the caller does not hold. The reasons are `malformed_key`, `unknown_key`, `invalid_key`, `disabled_key` and `expired_key`.

## 3. Account, Group, and API Key Stores

### 3.1 Store Architecture

Three YAML-backed stores hold accounts, groups and API keys, and the local login provider reads the first two.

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
classDiagram
    accTitle: L4 Detail -- Auth stores
    accDescr: AccountStore, GroupStore and APIKeyStore are YAML-backed stores with one file per entity. LocalAuthProvider verifies a password through AccountStore and resolves roles through GroupStore.
    class AccountStore {
        +create(username, password, groups)
        +verify_password(username, password)
        +reset_password(username, new_password)
    }
    class GroupStore {
        +create(name, roles, description)
        +add_member(group_name, username)
        +resolve_roles_for_member(username)
    }
    class APIKeyStore {
        +create(name, groups, description)
        +verify(submitted_key)
        +revoke(short_token)
    }
    class LocalAuthProvider {
        +authenticate(username, password) AuthContext
    }
    LocalAuthProvider --> AccountStore : verify password
    LocalAuthProvider --> GroupStore : resolve roles
```

*Figure 2. L4 Detail -- Auth stores. Arrows are calls.* Up: [Control plane](README.md).

An account's `groups` field names groups in `GroupStore`. `AccountStore` and `GroupStore` have `get`, `list`, `update` and `delete` as well, `GroupStore` has `remove_member`, and `APIKeyStore` has `get` and `list`. All stores are YAML-backed (one file per entity, filename = identity).

### 3.2 File Formats

```yaml
# config/auth/accounts/analyst1.yaml
enabled: true
password_hash: "$2b$12$LJ3m..."
groups: ["soc-analysts"]        # kept in step with the group files; grants nothing for a local account
created_at: "2026-03-31T02:00:00Z"
updated_at: "2026-03-31T02:00:00Z"
```

```yaml
# config/auth/groups/soc-analysts.yaml
description: "SOC analyst team"
roles: ["data_analyst"]
members: ["analyst1", "analyst2"]
source_provider: ""              # identity provider the group is linked to (see 4.4)
source_id: ""                    # that provider's group ID; needs source_provider
```

```yaml
# config/auth/api-keys/ci-deploy.yaml
enabled: true
short_token: "8a3f2c91"
key_hash: "sha384:38b060a7..."
groups: ["infra-ops"]
org: "acme"                      # org its sessions are bound to, empty for none
description: "CI/CD pipeline deployer"
created_at: "2026-03-31T02:00:00Z"
```

### 3.3 REST API

```text
POST   /api/v1/auth/login                           # JWT login
POST   /api/v1/auth/refresh                          # Refresh JWT
POST   /api/v1/auth/logout                           # End the session
GET    /api/v1/auth/me                               # Current user info + permissions
GET    /api/v1/auth/permissions                      # Current user's resolved permissions
GET    /api/v1/auth/setup-status                     # First-login state (see 3.5)
POST   /api/v1/auth/setup/retire-admin               # Retire the bootstrap admin
GET    /api/v1/auth/oidc/{provider}/login            # OIDC sign-in (see 4)
GET    /api/v1/auth/oidc/{provider}/callback         # OIDC callback, mints the engine JWT
```

Account, group, API key, role and OIDC provider CRUD sit under
`/api/v1/auth/accounts`, `/api/v1/auth/groups`, `/api/v1/auth/api-keys`,
`/api/v1/auth/roles` and `/api/v1/auth/oidc-providers`. `openapi/openapi.json`
lists every route.

An account holds its roles only through its groups, so `POST /api/v1/auth/accounts` needs at least one group and a `PUT` cannot empty them (422).

### 3.4 Bootstrap Defaults

`bootstrap_auth()` seeds these groups when the group store is empty:

- `dfe-admins` -> roles: `[admin]`
- `dfe-analysts` -> roles: `[data_analyst]`
- `dfe-viewers` -> roles: `[data_viewer]`
- `dfe-infra` -> roles: `[infra_admin]`
- `dfe-ingest` -> roles: `[ingest_admin]`

The two seeded accounts, `admin` and `breakglass`, are both in `dfe-admins` ([section 3.5](rbac-first-login.md#35-first-login-the-two-seeded-accounts)).

### 3.5 First Login: the two seeded accounts

Moved to [rbac-first-login.md](rbac-first-login.md#35-first-login-the-two-seeded-accounts).
