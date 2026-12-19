<!-- Project: dfe-engine -->
# Governed Ops

How DFE is operated. Everything you can change in DFE (deployment dials, detection hunts, access control) is YAML in a git repo, and dfe-engine is a governed window onto it. The engine holds no config database and never touches the live cluster: it reads and writes the YAML through one git-native CRUD engine, `GitCrud`, applies RBAC, and commits. Argo CD reconciles the commit. Kill the engine and the UI and DFE keeps running on hand edits to the repo.

## Every write is one GitCrud commit

Every caller writes through GitCrud, which commits under the commit policy for Argo CD to reconcile.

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
  accTitle: L4 Detail -- Governed write path
  accDescr: dfe local, the Helm vars router, the backing services router and governance actions all write through GitCrud. GitCrud builds the message under the commit policy and commits through GitopsRepo, and Argo CD reconciles the commit.

  subgraph callers["Callers"]
    direction TB
    local["<b>dfe local</b>"]
    helm["<b>Helm vars router</b>"]
    backing["<b>Backing services router</b>"]
    actions["<b>Governance actions</b>"]
    local ~~~ helm
    helm ~~~ backing
    backing ~~~ actions
  end

  gitcrud["<b>GitCrud</b>"]

  policy["<b>Commit policy</b>"]
  repo["<b>GitopsRepo</b><br/><span>dulwich</span>"]

  argo["<b>Argo CD</b>"]

  callers -->|writes| gitcrud
  gitcrud -->|message| policy
  gitcrud -->|commit| repo
  repo --> argo
  class argo control
  class local,helm,backing,actions,gitcrud,policy,repo part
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
  style callers fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Governed write path. Argo CD is outside the engine.* Up: [L3 Components -- API server](../api-server.md).

Tier 1 is raw var CRUD over the overlay files (`/api/v1/helm`), admin-grade because it can set anything. Tier 2 is curated actions (`/api/v1/governance`), each behind a permission of its name, so an operator can run `receiver-surge` without the keys to edit any var. RBAC binds to a resource class, an action or an operation, never to a field.

A `ResourceClass` names the directory a class lives in, how one resource is laid out, and its RBAC prefix. The default registry (`src/dfe_engine/gitcrud/registry.py`) covers the deploy repo. It holds `helmvars` (app-instance overlays under `values/`), `infravars` (cluster and platform overlays under `infra/`), `sources`, `compat_profiles`, `derived_schemas` and `meta_schemas` (under `config/sources/`, `config/compat-profiles/`, `config/schemas/derived/` and `config/schemas/definitions/`), `hunts` and `rules` (`config/hunts/`, `config/rules/`), `library` (`config/library/`), and the governance classes `accounts`, `groups`, `roles`, `actions`, `policies`, `ch_tiers`, `ch_service_roles` and `gov_settings` under `governance/`.

`infravars` shares the `helmvars` RBAC prefix in a separate directory: Argo hands the app generator's `values/*-values.yaml` glob to git as a pathspec, where `*` matches `/`, so anything under `values/` becomes an Argo application. Its surface is `/api/v1/backing-services`, and its reads are declared, never observed, because the engine runs no Kubernetes client.

Most classes are `FILE`, one YAML document per resource and one conflict domain per write. A class storing authored content is `BUNDLE`, a directory per resource with a `manifest.yaml` and payload files, so a reviewer diffs the language itself:

```text
config/library/<name>/manifest.yaml
config/library/<name>/versions/0001.vrl
config/library/<name>/current.vrl
```

Every mutation ends in one commit through `GitopsRepo`, which uses dulwich rather than the `git` CLI. `put_many` writes several resources in one commit, so an action touching N files is atomic, and `put_bundle` does the same for a manifest and its content files. The HEAD commit SHA is the concurrency token, and a stale one raises `ConcurrencyConflictError` carrying the current doc. `src/dfe_engine/gitcrud/commit_policy.py` enforces the [commit standard](gitops-commit-standard.md): it builds every message and its audit trailers, rejects `latest` and unpinned image refs and a `replicaCount` KEDA owns, and resolves direct commit or PR from the environment and the class.

## Writing a helm var

A Tier 1 var write is checked for the grant and the protected-var policy, then committed, against its `If-Match` base when the caller sends one.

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
    accTitle: L4 Detail -- Writing a helm var
    accDescr: The Helm vars router checks the caller's grant, validates the write and the protected-var policy, then GitCrud sets the key against the If-Match base and GitopsRepo commits. Argo CD reconciles the commit.
    autonumber
    participant user as Caller
    participant helm as Helm router
    participant policy as PolicyStore
    participant crud as GitCrud
    participant repo as GitopsRepo
    participant argo as Argo CD
    user->>helm: PUT var, If-Match
    Note over helm: Grant, validate_write
    helm->>policy: Protected?
    helm->>crud: set_key
    alt stale base
        crud-->>user: 409, current doc
    end
    crud->>repo: Commit
    repo-->>argo: New commit
```

*Figure 2. L4 Detail -- Writing a helm var. The 409 goes back to the caller, and Argo CD is told of the new commit.* Up: [L3 Components -- API server](../api-server.md).

The full path is `PUT /api/v1/helm/files/{name}/vars/{path}`, for example `receiver-default-values` and `keda.maxReplicaCount`. A production `DFE_ENGINE_ENV` in team mode routes the write to a review branch instead of `main`. Validation, the protected-var check and the commit live in the engine, so the CLI and the API take the same path.

## Where the rest lives

- Actions, protected vars, rejected writes and action params are in [Governed actions](governed-ops-actions.md).
- The ClickHouse tier and tenant per identity is in [ClickHouse data RBAC](rbac-clickhouse.md).
- The hunt runner's claim, run and coordination tables are in [Hunt runner internals](../hunt-runner-internals.md).

## The smaller pieces

- `GET /api/v1/config/client` (any authenticated caller) hands the UI its API base, the Observe URL, the auth mode and feature flags at runtime, so one UI image runs in every environment.
- `src/dfe_engine/alerting/` is a scaffold: a rule model and a dispatcher with one sender, which logs. A hunt's alert destinations are delivered by `src/dfe_engine/hunts/delivery.py`.
- `dfe local` wraps GitCrud on a clone of the deploy repo for break-glass when the engine is down, with no action invoke ([dfe-cli-design.md](dfe-cli-design.md)).

The repo as source of truth underpins RBAC, the ClickHouse safety boundary and no double-run.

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
  accTitle: L4 Detail -- What governed ops rests on
  accDescr: The repo as source of truth and authority underpins RBAC at the class, action and operation level, ClickHouse as the safety boundary, and no double-run. A worker dying between its writes and the watermark repeats the window, and rule detections dedupe it.

  surv["<b>Repo is the source of truth</b>"]

  rbac["<b>RBAC per class, action, operation</b>"]
  chsafe["<b>ClickHouse quotas and limits</b>"]
  nodouble["<b>No double-run</b>"]

  crash["<b>Watermark after the writes</b>"]

  surv --> rbac
  surv --> chsafe
  surv --> nodouble
  nodouble --> crash
  class surv,rbac,chsafe,nodouble,crash part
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

*Figure 3. L4 Detail -- What governed ops rests on.* Up: [The DFE control-plane layer](README.md).

If a change cannot be made by committing YAML to the repo, it does not belong in the engine.
