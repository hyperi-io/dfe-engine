# Governed actions

The curated Tier 2 write path: an action is a named, permissioned set of var changes committed together. The Tier 1 var path and the write path they share are in [Governed Ops](governed-ops-design.md).

## Actions, protected vars and rejected writes

An `ActionDef` (`src/dfe_engine/governance/`) is a name, the permission needed to run it (`required_action`) and a list of `VarChange`s. `ActionStore.invoke` applies them all in one commit and honours the protected-var policy, so one violation aborts the whole action, and `dry_run` returns the diff without writing.

An action invoke checks the caller's grant and every change, then writes them all in one commit, or on one review branch in production with `DFE_ENGINE_GITOPS_MODE=team`.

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
    accTitle: L4 Detail -- Invoking an action
    accDescr: The governance router loads the action and checks the caller holds that action's required_action. ActionStore checks every change against the protected-var policy and writes them all in one commit through GitCrud.
    autonumber
    participant op as Operator
    participant gov as Governance API
    participant store as ActionStore
    participant pol as PolicyStore
    participant crud as GitCrud
    op->>gov: POST invoke
    gov->>store: Load the action
    Note over gov: Require its required_action
    gov->>store: invoke, actor, dry_run
    loop each change
        store->>pol: Enforce protected policy
    end
    store->>crud: put_many, one commit
    crud-->>op: Diff and commit SHA
```

*Figure 1. L4 Detail -- Invoking an action. The reply to the Operator carries the diff and commit SHA.* Up: [L3 Components -- API server](../api-server.md).

A `ProtectedPolicy` is a list of locked `cls:name:path` globs that both tiers respect, unless the caller holds `helmvars:override` (`infra_admin` and `admin` do). An action invoked by such a caller skips the locks too. A set or revert at a parent, or a set below a locked scalar, is rejected like a write to the var itself. A whole-document write is gated on the leaves it adds, changes or removes. Three policies ship: `baseline` locks image references, `storage-layout` locks the data-layer modes, the storage model, the `objectStore`, `tieredBlock` and `tieredObject` dial blocks and the disk size and class, and `sizing-locks` locks the Kafka sizing inputs, the KRaft controller layout and the cloud.

No grant lifts three rejections. A set or an action that lowers a declared node or broker count is rejected with a 400 naming the reason. The backing-services router and any action leaving one in the infra overlay enforce it, because the hazard is data loss. A revert that lowers or un-declares one needs `helmvars:override`, because the chart default it falls back to cannot be read. A `replicaCount` is rejected while KEDA owns the count (`keda.enabled`, else the chart default), because it would render nothing. A write or revert of a `read_only` value on a backing service DFE does not run (`managed_by` `provider` or `external` in `src/dfe_engine/backing/providers.yaml`) answers 409 `managed_by_provider`, because the chart deploys no store there.

## Permissions to define and invoke

Defining or replacing an action needs write on each class its changes name (`hunt:write` for `hunts`, `source:write` for `sources` and `compat_profiles`) as well as `governance:write`. Invoking it needs only its `required_action`, so an operator can run a dial somebody else was allowed to make. No action may change a hunt's `query`, `customers`, `customer_tenant_ids` or `org_lists`: that answers 403 `action_forbidden` at define and invoke. Invoke also answers 422 `invalid_document` for a change the hunts API's own write can't make: anything but `cron` and `enabled` on a hunt written from rule feeds, a rule's `orgs` or `held`, or a rule with no stored file.

## Action params and the closed sets

An action may declare `params`, each closed: an enum lists its values, a numeric both bounds, and there is no free-string type. A `VarChange.value` references a param as `{"$param": "level"}`, whole-value only, or with a `map` turning an enum value into a per-var literal. Substitution never reaches `cls`, `name` or `path` and there is no string interpolation, so params add no injection surface. A dangling reference or a map that misses an enum value is rejected at define time and at invoke only the caller's param values can fail (422 `invalid_params`).

A value of `{"$unset": true}` removes the path, handing the var back to the layer beneath, and an emptied parent map goes with it. `required_action` left empty derives `action:invoke:<name>`, which the shipped `dfe_operator` and `infra_admin` roles grant as `action:invoke:*`.

The contract enumerates every closed set: `GET /gitops/classes` (with `action_writable` exporting the no-governance-class guard), `.../classes/{cls}/resources` and `.../resources/{name}/vars`, each gated by that class's `:read` grant and holding only what the class's own routes show the caller, and `POST /governance/admin/actions/validate` returns every violation and the would-be diff without committing. That diff and an invoke's hold only what the same check lets the caller read. `not_shown` names the rest, and a refusal there gives no reason that depends on what is stored. An invoke returns 403 `action_forbidden` where the usual error code would give that reason. Schema fields hold `x-dfe-enum-source` annotations naming those endpoints ([ui-api-guide.md](ui-api-guide.md)).

The engine packages a standard library of dials in `src/dfe_engine/governance/resources/` and seeds it into every deploy repo, never rewriting an existing file: `receiver-surge` and `receiver-normal` (KEDA ceiling detents), `hunts-pause`, `hunts-resume` and `hunts-throttle`. dfe-deploy's template holds the same files, and its CI validates them (`tools/validate_governance.py` in dfe-deploy).
