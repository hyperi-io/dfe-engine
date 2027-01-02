# The DFE control-plane layer

The control-plane layer is the small set of repos that own the DFE control plane: configuration, RBAC, schema, the operator UI and the deploy target. A doc that says "the control-plane layer" means these repos. The data-plane repos (receiver, loader, transforms, fetcher, archiver, hunt runner) are services the control plane configures, outside the layer.

The API is the dfe-engine API, never "the dfe-api". The daemon is `dfe-engine` (`dfe-engine run`), the human CLI is `dfe`, and the engine's API settings read as `DFE_ENGINE_API_*`.

dfe-ui calls the engine, which reads dfe-schemas and commits to the deploy repo that Argo CD syncs with dfe-infra's ApplicationSets.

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
  accTitle: L4 Detail -- Control-plane repos
  accDescr: dfe-ui calls the engine API and dfe-schemas ships the schema trees the engine reads. The engine commits config to the deploy repo, which Argo CD syncs from dfe-infra's ApplicationSets.

  subgraph inputs["Inputs"]
    ui["<b>dfe-ui</b>"]
    schemas["<b>dfe-schemas</b>"]
  end

  engine["<b>dfe-engine</b>"]

  deploy[("<b>Deploy repo</b><br/><span>dfe-deploy</span>")]

  infra["<b>dfe-infra</b><br/><span>Argo CD</span>"]

  ui -->|API calls| engine
  schemas -->|schema trees| engine
  engine -->|commits| deploy
  deploy --> infra
  class schemas store
  class ui ui
  class engine,deploy,infra control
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
  style inputs fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Control-plane repos.* Up: [L2 Services -- dfe-engine](../architecture.md).

- dfe-engine is the config control plane and the sole authorisation decision point. It hosts the FastAPI API and the generated `dfe` CLI. Everything else in the layer keys off its API.
- dfe-schemas is the schema source of truth: the common event header, the hunt-results DDL and the profiles. The engine reads the version-pinned `dfe-schemas` wheel and creates the ClickHouse objects from it.
- dfe-ui is the operator console, a window over the engine API that decides nothing. It holds the engine-minted JWT and reads its expiry, and the engine verifies it.
- dfe-infra holds the charts, ApplicationSets and bootstrap that deploy the suite through Argo CD. It is never a config authority.
- dfe-deploy is the per-deployment read-write gitops repo the running engine commits to. dfe-deploy ships its starting content, and each deployment owns its copy.

## Each source of truth has one writer

Each holds one kind of authoritative state, every other component reads it or an artefact generated from it, and each has exactly one write path, so a change is auditable and consumers cannot diverge.

| Source of truth | Lives in | Written by |
|---|---|---|
| API surface, `openapi.json` | dfe-engine `openapi/` | `scripts/generate_openapi.py` |
| Schema: header, DDL, profiles | The `dfe-schemas` wheel | dfe-schemas commits |
| Deployment definition | Charts, values, overlays | Each app, dfe-infra, the engine |
| Deployed state, gitops YAML | dfe-deploy, one per deployment | The engine API, `dfe local` |
| AuthZ: RBAC roles and scopes | `rbac/roles.yaml`, scope constants | The role API, a code change |

- API surface: `openapi.json` is consumed by dfe-ui types, the Prism contract mock and the route map. It is generated from the FastAPI routes, never written by hand.
- Schema: the event header, the hunt-results DDL and the profiles live in dfe-schemas, in the `dfe-schemas` wheel pinned in `uv.lock`. The engine creates the ClickHouse objects from it at startup and `dfe schema` reads it.
- Deployment definition: it lives in each app's thin chart, built from its deployment contract, plus dfe-infra values and the deploy-repo overlays. Argo CD consumes it. Each app's release writes its chart, dfe-infra writes its values and the engine writes the overlays (one `values/<service>-<instance>-values.yaml` per app instance, each write a gitops commit). Where no chart runs (Compose), `src/dfe_engine/appmgmt/appconfig.py` merges an overlay's `config:` over the base config into the app's config file.
- Deployed state: dfe-deploy holds one per deployment. Argo CD consumes it and the engine reads it for current state. Every mutation is a git commit through the engine API and `dfe local` is the break-glass path when the daemon is down.
- AuthZ: roles live in `rbac/roles.yaml` under `DFE_CONFIG_DIR`, seeded from `src/dfe_engine/auth/resources/roles.yaml`. Scopes live in `src/dfe_engine/auth/rbac_scopes/scope_constants.py`. The API (`require_action`) and the CLI consume them. The engine's role API writes roles and a code change writes scopes.

The engine reads dfe-schemas and the RBAC roles, and Argo CD syncs the deploy repo with the charts and dfe-infra values.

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
  accTitle: L4 Detail -- Control-plane sources of truth
  accDescr: The engine reads the dfe-schemas trees and the RBAC roles, and commits overlays and config to the deploy repo. Argo CD syncs the deploy repo together with the charts and dfe-infra values.

  subgraph engreads["Read by the engine"]
    schemas[("<b>dfe-schemas</b>")]
    rbac[("<b>RBAC roles</b>")]
  end

  engine["<b>dfe-engine</b>"]

  subgraph argoreads["Read by Argo CD"]
    deploy[("<b>Deploy repo</b>")]
    charts[("<b>Charts</b><br/><span>and dfe-infra values</span>")]
  end

  argo["<b>Argo CD</b>"]

  schemas -->|schema trees| engine
  rbac -->|grants| engine
  engine -->|commits| deploy
  engine ~~~ charts
  deploy --> argo
  charts --> argo
  class schemas,rbac store
  class engine,deploy,charts,argo control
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
  style engreads fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style argoreads fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 2. L4 Detail -- Control-plane sources of truth.* Up: [L2 Services -- dfe-engine](../architecture.md).

To change one, go through its writer: edit the routes and regenerate the spec, commit to dfe-schemas, turn the engine's dials, or edit roles through the API. Never hand-edit a generated artefact such as `openapi.json` or a compiled overlay.

## The API source of truth

`openapi/openapi.json` is generated from the FastAPI app (`uv run python scripts/generate_openapi.py`) and committed. The routes feed it, and every consumer keys off the routes or the file, never off a hand-kept copy.

The dfe CLI and Swagger UI read the live routes, and dfe-ui and the Prism mock read the committed `openapi.json`.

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
  accTitle: L4 Detail -- openapi.json and its consumers
  accDescr: The FastAPI routes generate openapi.json and feed Swagger UI directly. The dfe CLI, dfe-ui types and the Prism mock read the committed file.

  routes["<b>FastAPI routes</b>"]

  subgraph fromroutes["From the routes"]
    spec[("<b>openapi.json</b>")]
    swagger["<b>Swagger UI</b>"]
  end

  subgraph fromspec["From openapi.json"]
    cli["<b>dfe CLI</b>"]
    ui["<b>dfe-ui types</b>"]
    mock["<b>Prism mock</b>"]
  end

  routes -->|generate| spec
  routes -->|served| swagger
  spec -->|read at start| cli
  spec -->|sync PR| ui
  spec -->|mounted| mock
  class spec store
  class ui ui
  class cli control
  class routes,swagger,mock part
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
  style fromroutes fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style fromspec fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 3. L4 Detail -- openapi.json and its consumers.* Up: [L2 Services -- dfe-engine](../architecture.md).

- The `dfe` CLI builds its whole command tree at runtime from the `openapi.json` beside it, or from the app where an install has no copy. An endpoint becomes a command with no CLI code once the spec is regenerated. An endpoint opts out with `x-scalo.cli.hidden`.
- dfe-ui copies both specs into its `@repo/dfe-engine-types` package through a PR the [sync workflow](type-safety-sync.md) opens, and generates its types from them.
- `docker-compose.dev.yaml` mounts `./openapi` into Prism. Swagger UI is served at `/docs` when `DFE_ENGINE_API_DOCS_ENABLED` allows it.

When the API changes, change the routes, regenerate `openapi.json`, and every consumer follows.

## Pages in this area

The RBAC pages share one section numbering. The [RBAC overview](rbac.md) maps each number to its page.

| Doc | Covers |
|---|---|
| [oidc-rbac-architecture.md](oidc-rbac-architecture.md) | the OIDC auth model, registry and adapters |
| [oidc-provider-operations.md](oidc-provider-operations.md) | the OIDC provider API and its infrastructure |
| [rbac.md](rbac.md) | auth paths, and where each RBAC section lives |
| [rbac-stores.md](rbac-stores.md) | credential storage and the account, group and key stores |
| [rbac-roles.md](rbac-roles.md) | roles, permissions and the authorization engine |
| [rbac-sign-in.md](rbac-sign-in.md) | identity resolution, group links, the sign-in allowlist |
| [rbac-first-login.md](rbac-first-login.md) | the seeded accounts, startup checks, passwords |
| [rbac-oidc-providers.md](rbac-oidc-providers.md) | provider config, secrets and adapters |
| [rbac-groups.md](rbac-groups.md) | IdP group sync and the checks on a link |
| [rbac-clickhouse.md](rbac-clickhouse.md) | ClickHouse tiers, tenants and who reads as whom |
| [rbac-engine-reads.md](rbac-engine-reads.md) | the engine's ClickHouse reads bound to a caller's orgs |
| [rbac-orgs.md](rbac-orgs.md) | org lifecycle and the dfe-hyperdx integration |
| [rbac-operations.md](rbac-operations.md) | audit, settings, module map and edge cases |
| [rbac-vocabulary.md](rbac-vocabulary.md) | role and group names and terms across the suite |

Frontend work starts at the [UI API guide](ui-api-guide.md).

| Doc | Covers |
|---|---|
| [governed-ops-design.md](governed-ops-design.md) | GitCrud and the write path for helm vars |
| [governed-ops-actions.md](governed-ops-actions.md) | curated actions, protected vars, action params |
| [gitops-commit-standard.md](gitops-commit-standard.md) | machine-commit conventions for gitops repos |
| [packs.md](packs.md) | installing, updating and removing a pack of sources, rules and hunts |
| [synthetic-data.md](synthetic-data.md) | reference packs, lookalike scrub, demo streams |
| [ui-api-guide.md](ui-api-guide.md) | frontend integration guide and endpoint reference |
| [type-safety-sync.md](type-safety-sync.md) | OpenAPI and RBAC-scope type sync to dfe-ui |
| [dfe-cli-design.md](dfe-cli-design.md) | how the `dfe` client CLI is built and resolves profiles |

One-time IdP setup for a customer's IdP admin is in the [idp-setup guides](idp-setup/README.md): [Google](idp-setup/google.md), [Entra](idp-setup/entra.md) and [Okta](idp-setup/okta.md). They cover the sign-in client, groups and the values to send the operator.

The system map is [../architecture.md](../architecture.md).
