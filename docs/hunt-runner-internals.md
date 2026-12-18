# Hunt runner internals

How a hunt fire is claimed, run and coordinated. The pod-level view, the interfaces and the metrics are in [Hunt runner](hunt-runner.md).

## The hunt runner

`src/dfe_engine/hunts/`. A hunt is a rule query on a schedule that writes matched rows to a table. Hunts are never assigned to pods: workers pull due runs from a ClickHouse lease table, and a dead pod's leases expire and are reclaimed. The ClickHouse the hunts query holds the lease, watermark and state, and with no row locks a claim is optimistic: insert a lease, then resolve the winner.

One worker wins each fire's claim, runs the window and advances the watermark.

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
flowchart TB
  accTitle: L4 Detail -- Hunt claim and run
  accDescr: When a fire is due, runner workers race to claim it in hunt_lease. The winner runs the window query, writes matched rows to the results table and advances hunt_watermark, which sets the next window.

  due(["<b>Fire due</b>"])

  subgraph workers["Runner workers"]
    direction LR
    w1["<b>Worker</b>"]
    w2["<b>Worker</b>"]
  end

  lease[("<b>hunt_lease</b>")]

  run["<b>Run the window query</b>"]

  subgraph written["Written by the run"]
    direction LR
    results[("<b>Results table</b>")]
    watermark[("<b>hunt_watermark</b>")]
  end

  due --> workers
  workers -->|claim| lease
  lease --> run
  run --> results
  run --> watermark
  watermark -.->|next window| workers
  class lease,results,watermark store
  class due,w1,w2,run part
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
  style workers fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style written fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 5. L4 Detail -- Hunt claim and run. The arrow labelled next window is the next run reading the watermark.* Up: [L3 Components -- Hunt runner](hunt-runner.md).

`phase_offset` in `src/dfe_engine/hunts/schedule.py` gives each hunt a stable offset inside its interval from a hash of its id, so hunts on one schedule spread out. `latest_fire` names the most recent fire at or before now, and it stays owed until its watermark is written. A global cap limits concurrent runs.

To claim, a worker reads the hunt free, inserts a lease row and a marker for itself, waits a settle, and keeps the claim only if its row landed within the settle and is still the latest. Lease writes reach a majority of replicas and lease reads go through `FINAL`, so every worker names the same winner (`src/dfe_engine/hunts/ch_coordinator.py`). An overrun defers rather than starting a second copy, and flags `too_aggressive` so the UI can say the schedule is too tight.

A fire goes from due to running to done, and an expired lease sends it back to due.

```mermaid
stateDiagram-v2
    direction LR
    accTitle: L4 Detail -- Hunt fire lifecycle
    accDescr: A fire is due at its offset, deferred while the previous run is still going, running once a worker claims it, and done once its query commits and the watermark advances. A run with an expired lease goes back to due.
    [*] --> Due: offset reached
    Due --> Deferred: still running
    Deferred --> Due: run finished
    Due --> Running: claimed
    Running --> Due: lease expired
    Running --> Done: committed
    Done --> [*]
```

*Figure 6. L4 Detail -- Hunt fire lifecycle.* Up: [L3 Components -- Hunt runner](hunt-runner.md).

Each run is incremental and crash-safe. Every statement holds a `{window}` placeholder, which the worker fills with the window predicate on the hunt's timestamp field (`src/dfe_engine/hunts/worker.py`), and the watermark advances only after the query commits, so a pod killed mid-run re-runs the same window. The field is `_timestamp_load` unless a hunt's `timestamp_field` overrides it (`src/dfe_engine/hunts/spec_loader.py`). `HuntRunner.tick(now)` is one cycle: find due hunts that are not already active, then claim up to the cap and run each at its window.

Three ReplacingMergeTree tables in the effective data database, keyed by `hunt_id`, coordinate the runners. `hunt_run` (one row per fire) and `hunt_runner_heartbeat` (one row per runner) sit beside them.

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
erDiagram
    accTitle: L4 Detail -- Hunt coordination tables
    accDescr: hunt_lease holds the owner and lease expiry of each hunt's current fire, hunt_watermark how far each hunt has run, and hunt_state its overrun count and too_aggressive flag. All three are keyed by hunt_id.
    hunt_lease {
        string hunt_id
        string owner
        int64 fire
        int64 lease_until
        datetime64 claimed
    }
    hunt_watermark {
        string hunt_id
        int64 watermark
        datetime64 updated
    }
    hunt_state {
        string hunt_id
        int64 overrun_count
        uint8 too_aggressive
        datetime64 updated
    }
```

*Figure 7. L4 Detail -- Hunt coordination tables.* Up: [L3 Components -- Hunt runner](hunt-runner.md).
