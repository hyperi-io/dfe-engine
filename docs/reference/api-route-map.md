# API route map

Where each engine API operation goes in the resource hierarchy. `scripts/route_map.py` generates this page from the engine's routes, `scripts/route-plan.toml` and `scripts/route-consumers.json`: change those and run `uv run python scripts/generate_openapi.py`, never this page.

One row per operation in the app's spec, which holds every operation a deployment can serve. **New** is where it goes, and its operation id and `dfe` CLI command come from that path. **Consumers** counts the files in each repo that name the old path, whatever the method (ui = dfe-ui b5c4389e7f84, infra = dfe-infra 164f46877835, docker = dfe-docker a1e572a1570a, cli = dfe-engine 00d18ca3b046). Every path is below `/api/v1`. An operation the engine serves but the schema leaves out is listed under [Not in the schema](#not-in-the-schema).

## Summary

The 350 operations, by what happens to each:

| Status | Operations | Meaning |
| --- | ---: | --- |
| moved | 88 | A new path, method or both |
| merged into | 10 | Folded into the operation **New** names |
| unchanged | 77 | Same method and path |
| frozen | 31 | Kept as it is |
| decide | 144 | Not placed yet: see its question |
| removed | 0 | Gone, with nothing in its place |
| total | 350 | - |

## Questions

The 26 open questions, with the operations each holds:

| Question | Operations |
| --- | ---: |
| [apps-depth](#apps-depth) | 22 |
| [detection-rules](#detection-rules) | 20 |
| [groups-scope](#groups-scope) | 11 |
| [hunts-orgs](#hunts-orgs) | 10 |
| [compute-helpers](#compute-helpers) | 8 |
| [queries](#queries) | 7 |
| [synthetic-data](#synthetic-data) | 7 |
| [repository](#repository) | 6 |
| [services-overlap](#services-overlap) | 6 |
| [alert-destinations](#alert-destinations) | 5 |
| [derived-schemas](#derived-schemas) | 5 |
| [helm-vars](#helm-vars) | 4 |
| [overlays](#overlays) | 4 |
| [accounts-me](#accounts-me) | 3 |
| [clickhouse-cloud](#clickhouse-cloud) | 3 |
| [fieldmap-defaults](#fieldmap-defaults) | 3 |
| [gitops-classes](#gitops-classes) | 3 |
| [samples](#samples) | 3 |
| [client-config](#client-config) | 2 |
| [hyperdx](#hyperdx) | 2 |
| [lifecycle](#lifecycle) | 2 |
| [pipeline-templates](#pipeline-templates) | 2 |
| [source-schema-overlap](#source-schema-overlap) | 2 |
| [usage-scope](#usage-scope) | 2 |
| [defaults-apply](#defaults-apply) | 1 |
| [deployment-facts](#deployment-facts) | 1 |

## deployment

12 operations under deployment, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /app-contracts/{service}` | `GET /deployment/apps/{app}/contract` | moved [1] | 0 |
| `GET /apps` | `GET /deployment/apps` | moved | ui 4, infra 2 |
| `POST /apps/{service}/instances` | `PUT /deployment/apps/{app}/instances/{instance}` | moved [2] | ui 3 |
| `GET /apps/{service}/{instance}` | `GET /deployment/apps/{app}/instances/{instance}` | moved | ui 2, docker 1 |
| `DELETE /apps/{service}/{instance}` | `DELETE /deployment/apps/{app}/instances/{instance}` | moved | ui 2, docker 1 |
| `GET /backing-services` | `GET /deployment/backing-services` | moved | ui 2, infra 1 |
| `GET /backing-services/{service}` | `GET /deployment/backing-services/{service}` | moved | 0 |
| `GET /deployment/admin-links` | `GET /deployment/admin-links` | unchanged | ui 4 |
| `GET /kafka/topics` | `GET /deployment/topics` | moved | infra 1 |
| `POST /kafka/topics/ensure` | `POST /deployment/topics/ensure` | moved | 0 |
| `POST /kafka/topics/remove` | `POST /deployment/topics/remove` | moved | 0 |
| `POST /kafka/topics/update` | `POST /deployment/topics/update` | moved | 0 |

Notes:

1. One contract per app image, so a singleton under the app.
2. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).

The operation id and CLI command of each new path under deployment:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /deployment/admin-links` | `deployment.admin-links.list` | `dfe deployment admin-links list` |
| `GET /deployment/apps` | `deployment.apps.list` | `dfe deployment apps list` |
| `GET /deployment/apps/{app}/contract` | `deployment.apps.contract.get` | `dfe deployment apps contract get` |
| `GET /deployment/apps/{app}/instances/{instance}` | `deployment.apps.instances.get` | `dfe deployment apps instances get` |
| `PUT /deployment/apps/{app}/instances/{instance}` | `deployment.apps.instances.apply` | `dfe deployment apps instances apply` |
| `DELETE /deployment/apps/{app}/instances/{instance}` | `deployment.apps.instances.delete` | `dfe deployment apps instances delete` |
| `GET /deployment/backing-services` | `deployment.backing-services.list` | `dfe deployment backing-services list` |
| `GET /deployment/backing-services/{service}` | `deployment.backing-services.get` | `dfe deployment backing-services get` |
| `GET /deployment/topics` | `deployment.topics.list` | `dfe deployment topics list` |
| `POST /deployment/topics/ensure` | `deployment.topics.ensure` | `dfe deployment topics ensure` |
| `POST /deployment/topics/remove` | `deployment.topics.remove` | `dfe deployment topics remove` |
| `POST /deployment/topics/update` | `deployment.topics.update` | `dfe deployment topics update` |

## feeds

10 operations under feeds, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /feeds` | `GET /feeds` | unchanged | 0 |
| `GET /feeds/{name}` | `GET /feeds/{name}` | unchanged | 0 |
| `PUT /feeds/{name}` | `PUT /feeds/{name}` | unchanged | 0 |
| `DELETE /feeds/{name}` | `DELETE /feeds/{name}` | unchanged | 0 |
| `GET /feeds/{name}/items` | `GET /feeds/{name}/items` | unchanged | 0 |
| `GET /feeds/{name}/items/{item}` | `GET /feeds/{name}/items/{item}` | unchanged | 0 |
| `GET /feeds/{name}/items/{item}/choice` | `GET /feeds/{name}/items/{item}/choice` | unchanged | 0 |
| `PUT /feeds/{name}/items/{item}/choice` | `PUT /feeds/{name}/items/{item}/choice` | unchanged | 0 |
| `DELETE /feeds/{name}/items/{item}/choice` | `DELETE /feeds/{name}/items/{item}/choice` | unchanged | 0 |
| `POST /feeds/{name}/sync` | `POST /feeds/{name}/sync` | unchanged | 0 |

The operation id and CLI command of each new path under feeds:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /feeds` | `feeds.list` | `dfe feeds list` |
| `GET /feeds/{name}` | `feeds.get` | `dfe feeds get` |
| `PUT /feeds/{name}` | `feeds.apply` | `dfe feeds apply` |
| `DELETE /feeds/{name}` | `feeds.delete` | `dfe feeds delete` |
| `GET /feeds/{name}/items` | `feeds.items.list` | `dfe feeds items list` |
| `GET /feeds/{name}/items/{item}` | `feeds.items.get` | `dfe feeds items get` |
| `GET /feeds/{name}/items/{item}/choice` | `feeds.items.choice.get` | `dfe feeds items choice get` |
| `PUT /feeds/{name}/items/{item}/choice` | `feeds.items.choice.apply` | `dfe feeds items choice apply` |
| `DELETE /feeds/{name}/items/{item}/choice` | `feeds.items.choice.delete` | `dfe feeds items choice delete` |
| `POST /feeds/{name}/sync` | `feeds.sync` | `dfe feeds sync` |

## governance

<details>
<summary>Routing under governance</summary>

30 operations under governance, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /gitops/auto-merge` | `GET /governance/settings/{setting}` | moved [1] | ui 4 |
| `PUT /gitops/auto-merge` | `PUT /governance/settings/{setting}` | moved [1] | ui 4 |
| `GET /gitops/log` | `GET /governance/changes` | moved [2] | ui 3 |
| `GET /governance/actions` | `GET /governance/actions` | unchanged | ui 2 |
| `GET /governance/actions/{name}` | `GET /governance/actions/{action}` | moved [3] | ui 2 |
| `POST /governance/actions/{name}/invoke` | `POST /governance/actions/{action}/invoke` | moved [3] | ui 3 |
| `POST /governance/admin/actions` | `PUT /governance/actions/{action}` | moved [4] | ui 3 |
| `POST /governance/admin/actions/validate` | `PUT /governance/actions/{action}` | merged into [5] | 0 |
| `DELETE /governance/admin/actions/{name}` | `DELETE /governance/actions/{action}` | moved | ui 3 |
| `POST /governance/admin/policies` | `PUT /governance/policies/{policy}` | moved [4] | ui 2 |
| `DELETE /governance/admin/policies/{name}` | `DELETE /governance/policies/{policy}` | moved | ui 2 |
| `POST /governance/ch-rbac/reconcile` | `POST /governance/ch-rbac/reconcile` | unchanged | ui 2 |
| `GET /governance/hunt-schedule` | `GET /governance/hunt-schedule` | unchanged | 0 |
| `PUT /governance/hunt-schedule` | `PUT /governance/hunt-schedule` | unchanged | 0 |
| `GET /governance/policies` | `GET /governance/policies` | unchanged | ui 2 |
| `GET /governance/policies/{name}` | `GET /governance/policies/{policy}` | moved [3] | ui 2 |
| `GET /library` | `GET /governance/library` | moved | ui 3, infra 1 |
| `POST /library` | `PUT /governance/library/{item}` | moved [4] | ui 3, infra 1 |
| `GET /library/kinds` | `GET /governance/library/kinds` | moved | ui 2 |
| `GET /library/{artifact}` | `GET /governance/library/{item}` | moved | ui 4 |
| `PATCH /library/{artifact}` | `PUT /governance/library/{item}` | merged into [6] | ui 4 |
| `DELETE /library/{artifact}` | `DELETE /governance/library/{item}` | moved | ui 4 |
| `POST /library/{artifact}/rollback` | `POST /governance/library/{item}/rollback` | moved | ui 2 |
| `PUT /library/{artifact}/state` | `PUT /governance/library/{item}/state` | moved | ui 2 |
| `PUT /library/{artifact}/tags/{tag}` | `PUT /governance/library/{item}/tags/{tag}` | moved | ui 2 |
| `DELETE /library/{artifact}/tags/{tag}` | `DELETE /governance/library/{item}/tags/{tag}` | moved | ui 2 |
| `GET /library/{artifact}/usage` | `GET /governance/library/{item}/usage` | moved | ui 2 |
| `GET /library/{artifact}/versions` | `GET /governance/library/{item}/versions` | moved | ui 2 |
| `POST /library/{artifact}/versions` | `POST /governance/library/{item}/versions` | moved | ui 2 |
| `GET /library/{artifact}/versions/{version}` | `GET /governance/library/{item}/versions/{version}` | moved | ui 3 |

Notes:

1. Auto-merge is one of the governance settings.
2. The gitops log is the change history.
3. Same URL: the path parameter is renamed.
4. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
5. Validation is the apply with `dry_run=true`.
6. PATCH folds into the apply, which takes the whole desired state.

</details>

<details>
<summary>Names under governance</summary>

The operation id and CLI command of each new path under governance:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /governance/actions` | `governance.actions.list` | `dfe governance actions list` |
| `GET /governance/actions/{action}` | `governance.actions.get` | `dfe governance actions get` |
| `PUT /governance/actions/{action}` | `governance.actions.apply` | `dfe governance actions apply` |
| `DELETE /governance/actions/{action}` | `governance.actions.delete` | `dfe governance actions delete` |
| `POST /governance/actions/{action}/invoke` | `governance.actions.invoke` | `dfe governance actions invoke` |
| `POST /governance/ch-rbac/reconcile` | `governance.ch-rbac.reconcile` | `dfe governance ch-rbac reconcile` |
| `GET /governance/changes` | `governance.changes.list` | `dfe governance changes list` |
| `GET /governance/hunt-schedule` | `governance.hunt-schedule.get` | `dfe governance hunt-schedule get` |
| `PUT /governance/hunt-schedule` | `governance.hunt-schedule.apply` | `dfe governance hunt-schedule apply` |
| `GET /governance/library` | `governance.library.list` | `dfe governance library list` |
| `GET /governance/library/kinds` | `governance.library.kinds` | `dfe governance library kinds` |
| `GET /governance/library/{item}` | `governance.library.get` | `dfe governance library get` |
| `PUT /governance/library/{item}` | `governance.library.apply` | `dfe governance library apply` |
| `DELETE /governance/library/{item}` | `governance.library.delete` | `dfe governance library delete` |
| `POST /governance/library/{item}/rollback` | `governance.library.rollback` | `dfe governance library rollback` |
| `PUT /governance/library/{item}/state` | `governance.library.state.apply` | `dfe governance library state apply` |
| `PUT /governance/library/{item}/tags/{tag}` | `governance.library.tags.apply` | `dfe governance library tags apply` |
| `DELETE /governance/library/{item}/tags/{tag}` | `governance.library.tags.delete` | `dfe governance library tags delete` |
| `GET /governance/library/{item}/usage` | `governance.library.usage.get` | `dfe governance library usage get` |
| `GET /governance/library/{item}/versions` | `governance.library.versions.list` | `dfe governance library versions list` |
| `POST /governance/library/{item}/versions` | `governance.library.versions.create` | `dfe governance library versions create` |
| `GET /governance/library/{item}/versions/{version}` | `governance.library.versions.get` | `dfe governance library versions get` |
| `GET /governance/policies` | `governance.policies.list` | `dfe governance policies list` |
| `GET /governance/policies/{policy}` | `governance.policies.get` | `dfe governance policies get` |
| `PUT /governance/policies/{policy}` | `governance.policies.apply` | `dfe governance policies apply` |
| `DELETE /governance/policies/{policy}` | `governance.policies.delete` | `dfe governance policies delete` |
| `GET /governance/settings/{setting}` | `governance.settings.get` | `dfe governance settings get` |
| `PUT /governance/settings/{setting}` | `governance.settings.apply` | `dfe governance settings apply` |

</details>

## identity

<details>
<summary>Routing under identity</summary>

31 operations under identity, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /auth/accounts` | `GET /identity/accounts` | moved | ui 11 |
| `POST /auth/accounts` | `PUT /identity/accounts/{account}` | merged into [1] | ui 11 |
| `GET /auth/accounts/availability` | `PUT /identity/accounts/{account}` | merged into [2] | ui 2 |
| `GET /auth/accounts/{username}` | `GET /identity/accounts/{account}` | moved | ui 7 |
| `PUT /auth/accounts/{username}` | `PUT /identity/accounts/{account}` | moved | ui 7 |
| `DELETE /auth/accounts/{username}` | `DELETE /identity/accounts/{account}` | moved | ui 7 |
| `GET /auth/accounts/{username}/attributes` | `GET /identity/accounts/{account}/attributes` | moved | 0 |
| `PUT /auth/accounts/{username}/attributes` | `PUT /identity/accounts/{account}/attributes` | moved | 0 |
| `GET /auth/accounts/{username}/git-status` | `GET /identity/accounts/{account}/git-status` | moved | 0 |
| `DELETE /auth/accounts/{username}/identities/{key}` | `DELETE /identity/accounts/{account}/identities/{identity}` | moved | ui 2 |
| `POST /auth/accounts/{username}/reset-password` | `POST /identity/accounts/{account}/reset-password` | moved | ui 2 |
| `POST /auth/accounts/{username}/rotate-password` | `POST /identity/accounts/{account}/rotate-password` | moved | 0 |
| `GET /auth/accounts/{username}/sensitive-attributes` | `GET /identity/accounts/{account}/sensitive-attributes` | moved | 0 |
| `PUT /auth/accounts/{username}/sensitive-attributes` | `PUT /identity/accounts/{account}/sensitive-attributes` | moved | 0 |
| `GET /auth/api-keys` | `GET /identity/api-keys` | moved | ui 7 |
| `POST /auth/api-keys` | `POST /identity/api-keys` | moved | ui 7 |
| `DELETE /auth/api-keys/{short_token}` | `DELETE /identity/api-keys/{key}` | moved | ui 4 |
| `GET /auth/oidc-providers` | `GET /identity/oidc-providers` | moved | ui 5 |
| `POST /auth/oidc-providers` | `PUT /identity/oidc-providers/{provider}` | merged into [1] | ui 5 |
| `GET /auth/oidc-providers/{name}` | `GET /identity/oidc-providers/{provider}` | moved | ui 3 |
| `PUT /auth/oidc-providers/{name}` | `PUT /identity/oidc-providers/{provider}` | moved | ui 3 |
| `DELETE /auth/oidc-providers/{name}` | `DELETE /identity/oidc-providers/{provider}` | moved | ui 3 |
| `POST /auth/oidc-providers/{name}/sync` | `POST /identity/oidc-providers/{provider}/sync` | moved | ui 2 |
| `GET /auth/oidc-providers/{name}/test` | `GET /identity/oidc-providers/{provider}/test` | moved | ui 2 |
| `GET /auth/oidc-providers/{name}/verify-login` | `GET /identity/oidc-providers/{provider}/verify-login` | moved | ui 2 |
| `GET /auth/roles` | `GET /identity/roles` | moved | ui 7 |
| `POST /auth/roles` | `PUT /identity/roles/{role}` | merged into [1] | ui 7 |
| `GET /auth/roles/scopes` | `GET /identity/roles/scopes` | moved | ui 3 |
| `GET /auth/roles/{name}` | `GET /identity/roles/{role}` | moved | ui 6 |
| `PUT /auth/roles/{name}` | `PUT /identity/roles/{role}` | moved | ui 6 |
| `DELETE /auth/roles/{name}` | `DELETE /identity/roles/{role}` | moved | ui 6 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. Validation is the apply with `dry_run=true`.

</details>

<details>
<summary>Names under identity</summary>

The operation id and CLI command of each new path under identity:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /identity/accounts` | `identity.accounts.list` | `dfe identity accounts list` |
| `GET /identity/accounts/{account}` | `identity.accounts.get` | `dfe identity accounts get` |
| `PUT /identity/accounts/{account}` | `identity.accounts.apply` | `dfe identity accounts apply` |
| `DELETE /identity/accounts/{account}` | `identity.accounts.delete` | `dfe identity accounts delete` |
| `GET /identity/accounts/{account}/attributes` | `identity.accounts.attributes.get` | `dfe identity accounts attributes get` |
| `PUT /identity/accounts/{account}/attributes` | `identity.accounts.attributes.apply` | `dfe identity accounts attributes apply` |
| `GET /identity/accounts/{account}/git-status` | `identity.accounts.git-status` | `dfe identity accounts git-status` |
| `DELETE /identity/accounts/{account}/identities/{identity}` | `identity.accounts.identities.delete` | `dfe identity accounts identities delete` |
| `POST /identity/accounts/{account}/reset-password` | `identity.accounts.reset-password` | `dfe identity accounts reset-password` |
| `POST /identity/accounts/{account}/rotate-password` | `identity.accounts.rotate-password` | `dfe identity accounts rotate-password` |
| `GET /identity/accounts/{account}/sensitive-attributes` | `identity.accounts.sensitive-attributes.get` | `dfe identity accounts sensitive-attributes get` |
| `PUT /identity/accounts/{account}/sensitive-attributes` | `identity.accounts.sensitive-attributes.apply` | `dfe identity accounts sensitive-attributes apply` |
| `GET /identity/api-keys` | `identity.api-keys.list` | `dfe identity api-keys list` |
| `POST /identity/api-keys` | `identity.api-keys.create` | `dfe identity api-keys create` |
| `DELETE /identity/api-keys/{key}` | `identity.api-keys.delete` | `dfe identity api-keys delete` |
| `GET /identity/oidc-providers` | `identity.oidc-providers.list` | `dfe identity oidc-providers list` |
| `GET /identity/oidc-providers/{provider}` | `identity.oidc-providers.get` | `dfe identity oidc-providers get` |
| `PUT /identity/oidc-providers/{provider}` | `identity.oidc-providers.apply` | `dfe identity oidc-providers apply` |
| `DELETE /identity/oidc-providers/{provider}` | `identity.oidc-providers.delete` | `dfe identity oidc-providers delete` |
| `POST /identity/oidc-providers/{provider}/sync` | `identity.oidc-providers.sync` | `dfe identity oidc-providers sync` |
| `GET /identity/oidc-providers/{provider}/test` | `identity.oidc-providers.test` | `dfe identity oidc-providers test` |
| `GET /identity/oidc-providers/{provider}/verify-login` | `identity.oidc-providers.verify-login` | `dfe identity oidc-providers verify-login` |
| `GET /identity/roles` | `identity.roles.list` | `dfe identity roles list` |
| `GET /identity/roles/scopes` | `identity.roles.scopes` | `dfe identity roles scopes` |
| `GET /identity/roles/{role}` | `identity.roles.get` | `dfe identity roles get` |
| `PUT /identity/roles/{role}` | `identity.roles.apply` | `dfe identity roles apply` |
| `DELETE /identity/roles/{role}` | `identity.roles.delete` | `dfe identity roles delete` |

</details>

## ingest

9 operations under ingest, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /ingest/compat` | `GET /ingest/compat` | unchanged | ui 3 |
| `PUT /ingest/compat` | `PUT /ingest/compat` | unchanged | ui 3 |
| `GET /ingest/compat-profiles` | `GET /ingest/compat-profiles` | unchanged | ui 2 |
| `GET /ingest/compat-profiles/{profile}` | `GET /ingest/compat-profiles/{profile}` | unchanged | 0 |
| `GET /ingest/listeners` | `GET /ingest/listeners` | unchanged | 0 |
| `POST /ingest/listeners/{listener}/close` | `POST /ingest/listeners/{listener}/close` | unchanged | 0 |
| `POST /ingest/listeners/{listener}/open` | `POST /ingest/listeners/{listener}/open` | unchanged | 0 |
| `GET /ingest/rules` | `GET /ingest/rules` | unchanged | ui 3 |
| `POST /ingest/rules/order` | `POST /ingest/rules/order` | unchanged | ui 3 |

The operation id and CLI command of each new path under ingest:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /ingest/compat` | `ingest.compat.get` | `dfe ingest compat get` |
| `PUT /ingest/compat` | `ingest.compat.apply` | `dfe ingest compat apply` |
| `GET /ingest/compat-profiles` | `ingest.compat-profiles.list` | `dfe ingest compat-profiles list` |
| `GET /ingest/compat-profiles/{profile}` | `ingest.compat-profiles.get` | `dfe ingest compat-profiles get` |
| `GET /ingest/listeners` | `ingest.listeners.list` | `dfe ingest listeners list` |
| `POST /ingest/listeners/{listener}/close` | `ingest.listeners.close` | `dfe ingest listeners close` |
| `POST /ingest/listeners/{listener}/open` | `ingest.listeners.open` | `dfe ingest listeners open` |
| `GET /ingest/rules` | `ingest.rules.list` | `dfe ingest rules list` |
| `POST /ingest/rules/order` | `ingest.rules.order` | `dfe ingest rules order` |

## operations

3 operations under operations, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /operations` | `GET /operations` | unchanged [1] | ui 1 |
| `GET /operations/{operation}` | `GET /operations/{operation}` | unchanged [1] | ui 1 |
| `POST /operations/{operation}/cancel` | `POST /operations/{operation}/cancel` | unchanged [1] | ui 1 |

Notes:

1. Background tasks are operations (AIP-151).

The operation id and CLI command of each new path under operations:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /operations` | `operations.list` | `dfe operations list` |
| `GET /operations/{operation}` | `operations.get` | `dfe operations get` |
| `POST /operations/{operation}/cancel` | `operations.cancel` | `dfe operations cancel` |

## orgs

12 operations under orgs, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /orgs` | `GET /orgs` | unchanged | ui 13, infra 1 |
| `POST /orgs` | `PUT /orgs/{org}` | merged into [1] | ui 13, infra 1 |
| `GET /orgs/available-ids` | `GET /orgs/available-ids` | unchanged | 0 |
| `GET /orgs/{name}` | `GET /orgs/{org}` | moved [2] | ui 9, docker 1 |
| `PUT /orgs/{name}` | `PUT /orgs/{org}` | moved [2] | ui 9, docker 1 |
| `DELETE /orgs/{name}` | `DELETE /orgs/{org}` | moved [2] | ui 9, docker 1 |
| `GET /orgs/{org}/ingest-credentials` | `GET /orgs/{org}/ingest-credentials` | unchanged | 0 |
| `GET /orgs/{org}/ingest-credentials/{credential}` | `GET /orgs/{org}/ingest-credentials/{credential}` | unchanged | ui 1 |
| `PUT /orgs/{org}/ingest-credentials/{credential}` | `PUT /orgs/{org}/ingest-credentials/{credential}` | unchanged | ui 1 |
| `DELETE /orgs/{org}/ingest-credentials/{credential}` | `DELETE /orgs/{org}/ingest-credentials/{credential}` | unchanged | ui 1 |
| `DELETE /orgs/{org}/ingest-credentials/{credential}/previous-token` | `DELETE /orgs/{org}/ingest-credentials/{credential}/previous-token` | unchanged | 0 |
| `POST /orgs/{org}/ingest-credentials/{credential}/rotate` | `POST /orgs/{org}/ingest-credentials/{credential}/rotate` | unchanged | 0 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. Same URL: the path parameter is renamed.

The operation id and CLI command of each new path under orgs:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /orgs` | `orgs.list` | `dfe orgs list` |
| `GET /orgs/available-ids` | `orgs.available-ids` | `dfe orgs available-ids` |
| `GET /orgs/{org}` | `orgs.get` | `dfe orgs get` |
| `PUT /orgs/{org}` | `orgs.apply` | `dfe orgs apply` |
| `DELETE /orgs/{org}` | `orgs.delete` | `dfe orgs delete` |
| `GET /orgs/{org}/ingest-credentials` | `orgs.ingest-credentials.list` | `dfe orgs ingest-credentials list` |
| `GET /orgs/{org}/ingest-credentials/{credential}` | `orgs.ingest-credentials.get` | `dfe orgs ingest-credentials get` |
| `PUT /orgs/{org}/ingest-credentials/{credential}` | `orgs.ingest-credentials.apply` | `dfe orgs ingest-credentials apply` |
| `DELETE /orgs/{org}/ingest-credentials/{credential}` | `orgs.ingest-credentials.delete` | `dfe orgs ingest-credentials delete` |
| `DELETE /orgs/{org}/ingest-credentials/{credential}/previous-token` | `orgs.ingest-credentials.previous-token.delete` | `dfe orgs ingest-credentials previous-token delete` |
| `POST /orgs/{org}/ingest-credentials/{credential}/rotate` | `orgs.ingest-credentials.rotate` | `dfe orgs ingest-credentials rotate` |

## packs

6 operations under packs, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /packs` | `GET /packs` | unchanged | 0 |
| `GET /packs/{name}` | `GET /packs/{name}` | unchanged | 0 |
| `POST /packs/{name}/install` | `POST /packs/{name}/install` | unchanged | 0 |
| `POST /packs/{name}/plan` | `POST /packs/{name}/plan` | unchanged | 0 |
| `POST /packs/{name}/remove` | `POST /packs/{name}/remove` | unchanged | 0 |
| `POST /packs/{name}/update` | `POST /packs/{name}/update` | unchanged | 0 |

The operation id and CLI command of each new path under packs:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /packs` | `packs.list` | `dfe packs list` |
| `GET /packs/{name}` | `packs.get` | `dfe packs get` |
| `POST /packs/{name}/install` | `packs.install` | `dfe packs install` |
| `POST /packs/{name}/plan` | `packs.plan` | `dfe packs plan` |
| `POST /packs/{name}/remove` | `packs.remove` | `dfe packs remove` |
| `POST /packs/{name}/update` | `packs.update` | `dfe packs update` |

## rule-decisions

1 operation under rule-decisions, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /rule-decisions` | `GET /rule-decisions` | unchanged | 0 |

The operation id and CLI command of each new path under rule-decisions:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /rule-decisions` | `rule-decisions.list` | `dfe rule-decisions list` |

## rule-groups

5 operations under rule-groups, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /rule-groups` | `GET /rule-groups` | unchanged | 0 |
| `POST /rule-groups/preview` | `POST /rule-groups/preview` | unchanged | 0 |
| `GET /rule-groups/{name}` | `GET /rule-groups/{name}` | unchanged | 0 |
| `PUT /rule-groups/{name}` | `PUT /rule-groups/{name}` | unchanged | 0 |
| `DELETE /rule-groups/{name}` | `DELETE /rule-groups/{name}` | unchanged | 0 |

The operation id and CLI command of each new path under rule-groups:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /rule-groups` | `rule-groups.list` | `dfe rule-groups list` |
| `POST /rule-groups/preview` | `rule-groups.preview` | `dfe rule-groups preview` |
| `GET /rule-groups/{name}` | `rule-groups.get` | `dfe rule-groups get` |
| `PUT /rule-groups/{name}` | `rule-groups.apply` | `dfe rule-groups apply` |
| `DELETE /rule-groups/{name}` | `rule-groups.delete` | `dfe rule-groups delete` |

## rule-tunings

4 operations under rule-tunings, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /rule-tunings` | `GET /rule-tunings` | unchanged | 0 |
| `GET /rule-tunings/{name}` | `GET /rule-tunings/{name}` | unchanged | 0 |
| `PUT /rule-tunings/{name}` | `PUT /rule-tunings/{name}` | unchanged | 0 |
| `DELETE /rule-tunings/{name}` | `DELETE /rule-tunings/{name}` | unchanged | 0 |

The operation id and CLI command of each new path under rule-tunings:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /rule-tunings` | `rule-tunings.list` | `dfe rule-tunings list` |
| `GET /rule-tunings/{name}` | `rule-tunings.get` | `dfe rule-tunings get` |
| `PUT /rule-tunings/{name}` | `rule-tunings.apply` | `dfe rule-tunings apply` |
| `DELETE /rule-tunings/{name}` | `rule-tunings.delete` | `dfe rule-tunings delete` |

## schemas

11 operations under schemas, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /schemas` | `GET /schemas` | unchanged | ui 4, infra 1 |
| `POST /schemas/definitions/{schema_path}` | `PUT /schemas/{schema}` | moved [1] | ui 8 |
| `PATCH /schemas/definitions/{schema_path}` | `PUT /schemas/{schema}` | merged into [2] | ui 8 |
| `DELETE /schemas/definitions/{schema_path}` | `DELETE /schemas/{schema}` | moved | ui 8 |
| `GET /schemas/definitions/{schema_path}/export` | `GET /schemas/{schema}/export` | moved | ui 1 |
| `POST /schemas/definitions/{schema_path}/versions` | `POST /schemas/{schema}/versions` | moved | ui 2 |
| `GET /schemas/definitions/{schema_path}/versions/columns` | `GET /schemas/{schema}/versions/columns` | moved | ui 3 |
| `DELETE /schemas/definitions/{schema_path}/versions/{version}` | `DELETE /schemas/{schema}/versions/{version}` | moved | ui 2 |
| `POST /schemas/elastic-converter` | `POST /schemas/elastic-converter` | unchanged | ui 2 |
| `POST /schemas/import` | `POST /schemas/import` | unchanged | 0 |
| `GET /schemas/vocabulary` | `GET /schemas/vocabulary` | unchanged | ui 3 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. PATCH folds into the apply, which takes the whole desired state.

The operation id and CLI command of each new path under schemas:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /schemas` | `schemas.list` | `dfe schemas list` |
| `POST /schemas/elastic-converter` | `schemas.elastic-converter` | `dfe schemas elastic-converter` |
| `POST /schemas/import` | `schemas.import` | `dfe schemas import` |
| `GET /schemas/vocabulary` | `schemas.vocabulary` | `dfe schemas vocabulary` |
| `PUT /schemas/{schema}` | `schemas.apply` | `dfe schemas apply` |
| `DELETE /schemas/{schema}` | `schemas.delete` | `dfe schemas delete` |
| `GET /schemas/{schema}/export` | `schemas.export` | `dfe schemas export` |
| `POST /schemas/{schema}/versions` | `schemas.versions.create` | `dfe schemas versions create` |
| `GET /schemas/{schema}/versions/columns` | `schemas.versions.columns` | `dfe schemas versions columns` |
| `DELETE /schemas/{schema}/versions/{version}` | `schemas.versions.delete` | `dfe schemas versions delete` |

## sources

<details>
<summary>Routing under sources</summary>

30 operations under sources, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /field-maps/{standard}/{source}` | `GET /sources/{source}/field-maps/{field_map}` | moved | ui 2 |
| `DELETE /field-maps/{standard}/{source}` | `DELETE /sources/{source}/field-maps/{field_map}` | moved | ui 2 |
| `GET /schemas/{source_name}/json-paths` | `GET /sources/{source}/json-paths` | moved | ui 4 |
| `POST /schemas/{source_name}/promote-field` | `POST /sources/{source}/promote-field` | moved | ui 3 |
| `GET /schemas/{source_name}/sample-rows` | `GET /sources/{source}/sample-rows` | moved | ui 4 |
| `GET /sources` | `GET /sources` | unchanged | ui 12, infra 4, docker 3 |
| `POST /sources` | `PUT /sources/{source}` | merged into [1] | ui 12, infra 4, docker 3 |
| `POST /sources/bulk` | `POST /sources/bulk` | unchanged | ui 3 |
| `GET /sources/catalogue` | `GET /sources/catalogue` | unchanged | ui 3 |
| `GET /sources/catalogue-tags` | `GET /sources/catalogue-tags` | unchanged | ui 2 |
| `GET /sources/engines` | `GET /sources/engines` | unchanged | ui 2 |
| `POST /sources/from-catalogue` | `POST /sources/from-catalogue` | unchanged | ui 2 |
| `POST /sources/import` | `POST /sources/import` | unchanged | 0 |
| `POST /sources/reconcile-apps` | `POST /sources/reconcile-apps` | unchanged | 0 |
| `GET /sources/reserved-names` | `GET /sources/reserved-names` | unchanged | 0 |
| `POST /sources/seed` | `POST /sources/seed` | unchanged | ui 2 |
| `GET /sources/{name}` | `GET /sources/{source}` | moved [2] | ui 20, infra 2, docker 1 |
| `PUT /sources/{name}` | `PUT /sources/{source}` | moved [2] | ui 20, infra 2, docker 1 |
| `PATCH /sources/{name}` | `PUT /sources/{source}` | merged into [3] | ui 20, infra 2, docker 1 |
| `DELETE /sources/{name}` | `DELETE /sources/{source}` | moved [2] | ui 20, infra 2, docker 1 |
| `POST /sources/{name}/build` | `POST /sources/{source}/build` | moved [2] | ui 3 |
| `GET /sources/{name}/columns` | `GET /sources/{source}/columns` | moved [2] | ui 2 |
| `POST /sources/{name}/deploy` | `POST /sources/{source}/deploy` | moved [2] | ui 6, infra 1 |
| `GET /sources/{name}/export` | `GET /sources/{source}/export` | moved [2] | 0 |
| `GET /sources/{name}/flow` | `GET /sources/{source}/flow` | moved [2] | ui 4 |
| `GET /sources/{name}/lag` | `GET /sources/{source}/lag` | moved [2] | ui 2 |
| `POST /sources/{name}/plan` | `POST /sources/{source}/plan` | moved [2] | ui 2 |
| `GET /sources/{name}/signals` | `GET /sources/{source}/signals` | moved [2] | 0 |
| `GET /sources/{name}/versions/{version}` | `GET /sources/{source}/versions/{version}` | moved [2] | ui 2 |
| `POST /sources/{source}/sample` | `POST /sources/{source}/sample` | unchanged | 0 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. Same URL: the path parameter is renamed.
3. PATCH folds into the apply, which takes the whole desired state.

</details>

<details>
<summary>Names under sources</summary>

The operation id and CLI command of each new path under sources:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /sources` | `sources.list` | `dfe sources list` |
| `POST /sources/bulk` | `sources.bulk` | `dfe sources bulk` |
| `GET /sources/catalogue` | `sources.catalogue` | `dfe sources catalogue` |
| `GET /sources/catalogue-tags` | `sources.catalogue-tags` | `dfe sources catalogue-tags` |
| `GET /sources/engines` | `sources.engines` | `dfe sources engines` |
| `POST /sources/from-catalogue` | `sources.from-catalogue` | `dfe sources from-catalogue` |
| `POST /sources/import` | `sources.import` | `dfe sources import` |
| `POST /sources/reconcile-apps` | `sources.reconcile-apps` | `dfe sources reconcile-apps` |
| `GET /sources/reserved-names` | `sources.reserved-names` | `dfe sources reserved-names` |
| `POST /sources/seed` | `sources.seed` | `dfe sources seed` |
| `GET /sources/{source}` | `sources.get` | `dfe sources get` |
| `PUT /sources/{source}` | `sources.apply` | `dfe sources apply` |
| `DELETE /sources/{source}` | `sources.delete` | `dfe sources delete` |
| `POST /sources/{source}/build` | `sources.build` | `dfe sources build` |
| `GET /sources/{source}/columns` | `sources.columns.list` | `dfe sources columns list` |
| `POST /sources/{source}/deploy` | `sources.deploy` | `dfe sources deploy` |
| `GET /sources/{source}/export` | `sources.export` | `dfe sources export` |
| `GET /sources/{source}/field-maps/{field_map}` | `sources.field-maps.get` | `dfe sources field-maps get` |
| `DELETE /sources/{source}/field-maps/{field_map}` | `sources.field-maps.delete` | `dfe sources field-maps delete` |
| `GET /sources/{source}/flow` | `sources.flow` | `dfe sources flow` |
| `GET /sources/{source}/json-paths` | `sources.json-paths` | `dfe sources json-paths` |
| `GET /sources/{source}/lag` | `sources.lag` | `dfe sources lag` |
| `POST /sources/{source}/plan` | `sources.plan` | `dfe sources plan` |
| `POST /sources/{source}/promote-field` | `sources.promote-field` | `dfe sources promote-field` |
| `POST /sources/{source}/sample` | `sources.sample` | `dfe sources sample` |
| `GET /sources/{source}/sample-rows` | `sources.sample-rows` | `dfe sources sample-rows` |
| `GET /sources/{source}/signals` | `sources.signals` | `dfe sources signals` |
| `GET /sources/{source}/versions/{version}` | `sources.versions.get` | `dfe sources versions get` |

</details>

## system

11 operations under system, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /system/defaults` | `GET /system/defaults` | unchanged | ui 2 |
| `PATCH /system/defaults` | `PUT /system/defaults` | moved [1] | ui 2 |
| `GET /system/defaults/drift` | `GET /system/defaults/drift` | unchanged | ui 2 |
| `GET /system/organisation` | `GET /system/organisation` | unchanged | ui 6 |
| `PUT /system/organisation` | `PUT /system/organisation` | unchanged | ui 6 |
| `GET /system/retention` | `GET /system/retention` | unchanged | ui 2 |
| `PUT /system/retention` | `PUT /system/retention` | unchanged | ui 2 |
| `GET /system/schema` | `GET /system/schema` | unchanged | infra 100, docker 3 |
| `GET /system/settings` | `GET /system/settings` | unchanged | ui 3 |
| `GET /system/status` | `GET /system/status` | unchanged | 0 |
| `GET /system/version` | `GET /system/version` | unchanged | ui 3, infra 1 |

Notes:

1. PATCH folds into the apply, which takes the whole desired state.

The operation id and CLI command of each new path under system:

| New | Operation id | CLI |
| --- | --- | --- |
| `GET /system/defaults` | `system.defaults.get` | `dfe system defaults get` |
| `PUT /system/defaults` | `system.defaults.apply` | `dfe system defaults apply` |
| `GET /system/defaults/drift` | `system.defaults.drift` | `dfe system defaults drift` |
| `GET /system/organisation` | `system.organisation.get` | `dfe system organisation get` |
| `PUT /system/organisation` | `system.organisation.apply` | `dfe system organisation apply` |
| `GET /system/retention` | `system.retention.get` | `dfe system retention get` |
| `PUT /system/retention` | `system.retention.apply` | `dfe system retention apply` |
| `GET /system/schema` | `system.schema` | `dfe system schema` |
| `GET /system/settings` | `system.settings` | `dfe system settings` |
| `GET /system/status` | `system.status` | `dfe system status` |
| `GET /system/version` | `system.version` | `dfe system version` |

## Frozen: protocol

Protocol surface: token issue, OIDC or SCIM (RFC 7644) fixes its format.

<details>
<summary>Frozen operations under protocol</summary>

The 31 frozen operations keep their paths:

| Operation | Operation id | CLI | Consumers |
| --- | --- | --- | --- |
| `POST /auth/login` | `auth.login` | `dfe auth login` | ui 12, infra 1, docker 2, cli 1 |
| `POST /auth/logout` | `auth.logout` | `dfe auth logout` | ui 4 |
| `GET /auth/me` | `auth.me.list` | `dfe auth me list` | ui 12, cli 1 |
| `POST /auth/oidc/link` | `auth.oidc.link` | `dfe auth oidc link` | ui 2 |
| `POST /auth/oidc/reauth` | `auth.oidc.reauth` | `dfe auth oidc reauth` | ui 3 |
| `GET /auth/oidc/{provider}/callback` | `auth.oidc.callback.list` | `dfe auth oidc callback list` | ui 2, infra 3 |
| `GET /auth/oidc/{provider}/login` | `auth.oidc.login.list` | `dfe auth oidc login list` | ui 3, infra 1 |
| `GET /auth/permissions` | `auth.permissions.list` | `dfe auth permissions list` | ui 2 |
| `POST /auth/reauth` | `auth.reauth` | `dfe auth reauth` | ui 10, docker 1 |
| `POST /auth/recovery/admin` | `auth.recovery.admin` | `dfe auth recovery admin` | 0 |
| `POST /auth/recovery/login` | `auth.recovery.login` | `dfe auth recovery login` | 0 |
| `GET /auth/recovery/tokens` | `auth.recovery.token-status` | `dfe auth recovery token-status` | 0 |
| `POST /auth/recovery/tokens` | `auth.recovery.issue-tokens` | `dfe auth recovery issue-tokens` | 0 |
| `POST /auth/refresh` | `auth.refresh` | `dfe auth refresh` | ui 5 |
| `GET /auth/setup-status` | `auth.setup-status.list` | `dfe auth setup-status list` | ui 6, infra 5, docker 2 |
| `POST /auth/setup/retire-admin` | `auth.setup.retire-admin` | `dfe auth setup retire-admin` | infra 1, docker 1 |
| `GET /scim/v2/Groups` | `scim.v2.groups.list` | `dfe scim v2 groups list` | 0 |
| `POST /scim/v2/Groups` | `scim.v2.groups.create` | `dfe scim v2 groups create` | 0 |
| `GET /scim/v2/Groups/{group_id}` | `scim.v2.groups.get` | `dfe scim v2 groups get` | 0 |
| `PUT /scim/v2/Groups/{group_id}` | `scim.v2.groups.apply` | `dfe scim v2 groups apply` | 0 |
| `PATCH /scim/v2/Groups/{group_id}` | `scim.v2.groups.update` | `dfe scim v2 groups update` | 0 |
| `DELETE /scim/v2/Groups/{group_id}` | `scim.v2.groups.delete` | `dfe scim v2 groups delete` | 0 |
| `GET /scim/v2/ResourceTypes` | `scim.v2.resource-types.list` | `dfe scim v2 resource-types list` | 0 |
| `GET /scim/v2/Schemas` | `scim.v2.schemas.list` | `dfe scim v2 schemas list` | 0 |
| `GET /scim/v2/ServiceProviderConfig` | `scim.v2.service-provider-config.list` | `dfe scim v2 service-provider-config list` | 0 |
| `GET /scim/v2/Users` | `scim.v2.users.list` | `dfe scim v2 users list` | infra 1 |
| `POST /scim/v2/Users` | `scim.v2.users.create` | `dfe scim v2 users create` | infra 1 |
| `GET /scim/v2/Users/{user_id}` | `scim.v2.users.get` | `dfe scim v2 users get` | 0 |
| `PUT /scim/v2/Users/{user_id}` | `scim.v2.users.apply` | `dfe scim v2 users apply` | 0 |
| `PATCH /scim/v2/Users/{user_id}` | `scim.v2.users.update` | `dfe scim v2 users update` | 0 |
| `DELETE /scim/v2/Users/{user_id}` | `scim.v2.users.delete` | `dfe scim v2 users delete` | 0 |

</details>

## To decide

### apps-depth

An instance's children sit 4 levels deep under the `deployment` root: drop `deployment` from the apps path, or raise the depth limit to 4.

<details>
<summary>Operations under apps-depth</summary>

The 22 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /apps/{service}/{instance}/config` | ui 3 |
| `PUT /apps/{service}/{instance}/config` | ui 3 |
| `DELETE /apps/{service}/{instance}/config` | ui 3 |
| `GET /apps/{service}/{instance}/files/{set_name}` | ui 3 |
| `POST /apps/{service}/{instance}/files/{set_name}/copy` | ui 2 |
| `POST /apps/{service}/{instance}/files/{set_name}/dry-run` | ui 2 |
| `POST /apps/{service}/{instance}/files/{set_name}/link` | ui 2 |
| `GET /apps/{service}/{instance}/files/{set_name}/links` | ui 2 |
| `POST /apps/{service}/{instance}/files/{set_name}/relink` | ui 2 |
| `GET /apps/{service}/{instance}/files/{set_name}/{filename}` | ui 4, infra 1, docker 1 |
| `PUT /apps/{service}/{instance}/files/{set_name}/{filename}` | ui 4, infra 1, docker 1 |
| `DELETE /apps/{service}/{instance}/files/{set_name}/{filename}` | ui 4, infra 1, docker 1 |
| `GET /apps/{service}/{instance}/history` | ui 2 |
| `GET /apps/{service}/{instance}/metrics` | ui 2 |
| `GET /apps/{service}/{instance}/metrics/series` | ui 2 |
| `GET /apps/{service}/{instance}/metrics/totals` | ui 2 |
| `GET /apps/{service}/{instance}/routing` | ui 2 |
| `POST /apps/{service}/{instance}/routing/sync` | ui 2 |
| `GET /apps/{service}/{instance}/scaling` | ui 5 |
| `PUT /apps/{service}/{instance}/scaling` | ui 5 |
| `GET /apps/{service}/{instance}/status` | ui 2 |
| `GET /apps/{service}/{instance}/values` | 0 |

</details>

### detection-rules

Detection rules (hunt SQL and [CEL](https://cel.dev/)): `rules` is kept for routing rules under `sources` and `ingest`, so these need a place of their own.

<details>
<summary>Operations under detection-rules</summary>

The 20 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /rules` | ui 6, infra 1 |
| `POST /rules` | ui 6, infra 1 |
| `GET /rules-v2` | ui 2 |
| `POST /rules-v2` | ui 2 |
| `POST /rules-v2/from-hyperdx` | 0 |
| `POST /rules-v2/preview` | 0 |
| `POST /rules-v2/run` | ui 2 |
| `POST /rules-v2/validate` | ui 2 |
| `GET /rules-v2/{name}` | ui 2 |
| `PUT /rules-v2/{name}` | ui 2 |
| `DELETE /rules-v2/{name}` | ui 2 |
| `GET /rules-v2/{name}/executions` | ui 2 |
| `POST /rules/from-hyperdx` | 0 |
| `POST /rules/from-hyperdx/validate` | 0 |
| `POST /rules/import` | 0 |
| `POST /rules/preview` | 0 |
| `POST /rules/validate` | ui 2 |
| `GET /rules/{name}` | ui 6 |
| `PUT /rules/{name}` | ui 6 |
| `DELETE /rules/{name}` | ui 6 |

</details>

### groups-scope

A group is system- or org-scoped, so `orgs/{org}/groups` cannot own a system group: one `identity/groups/{group}` collection with the scope as a field, or split between the two.

The 11 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /auth/groups` | ui 7 |
| `POST /auth/groups` | ui 7 |
| `GET /auth/groups/{name}` | ui 4 |
| `PUT /auth/groups/{name}` | ui 4 |
| `DELETE /auth/groups/{name}` | ui 4 |
| `GET /auth/groups/{name}/attributes` | 0 |
| `PUT /auth/groups/{name}/attributes` | 0 |
| `POST /auth/groups/{name}/members` | ui 2 |
| `DELETE /auth/groups/{name}/members/{username}` | ui 2 |
| `GET /auth/groups/{name}/sensitive-attributes` | 0 |
| `PUT /auth/groups/{name}/sensitive-attributes` | 0 |

### hunts-orgs

A hunt can target several customer orgs, so `orgs/{org}/hunts` cannot own every hunt.

The 10 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /hunts` | ui 6, infra 1 |
| `POST /hunts` | ui 6, infra 1 |
| `GET /hunts/status` | ui 2 |
| `GET /hunts/{name}` | ui 7 |
| `PUT /hunts/{name}` | ui 7 |
| `DELETE /hunts/{name}` | ui 7 |
| `PUT /hunts/{name}/alert-destinations/{destination}` | 0 |
| `DELETE /hunts/{name}/alert-destinations/{destination}` | 0 |
| `GET /hunts/{name}/executions` | ui 2 |
| `POST /hunts/{name}/run` | 0 |

### compute-helpers

A compute-only helper that owns no resource: an action on the resource it serves, or a shared root for helpers.

The 8 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `POST /authoring/ai/create` | 0 |
| `POST /authoring/ai/generate-vrl` | 0 |
| `POST /authoring/ai/review` | 0 |
| `POST /authoring/ai/suggest-schema` | 0 |
| `POST /authoring/from-hyperdx` | 0 |
| `POST /authoring/scaffold` | 0 |
| `POST /cel/check` | ui 2 |
| `POST /cel/check-batch` | ui 2 |

### queries

No root holds queries: parameterised views, direct SQL, storage listings and the cost leaderboard.

The 7 operations this question holds:

| Operation | Consumers |
| --- | ---: |
| `GET /queries/cost-leaderboard` | 0 |
| `POST /queries/raw` | 0 |
| `POST /queries/sql` | 0 |
| `GET /queries/views` | 0 |
| `GET /queries/views/namespaces` | 0 |
| `GET /queries/views/{label}` | 0 |
| `POST /queries/views/{label}/execute` | 0 |

### synthetic-data

No root holds synthetic data.

The 7 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `POST /synthetic-data/generate` | 0 |
| `POST /synthetic-data/lookalike` | 0 |
| `GET /synthetic-data/packs` | 0 |
| `POST /synthetic-data/stream` | ui 1 |
| `GET /synthetic-data/streams` | 0 |
| `GET /synthetic-data/streams/{operation}` | ui 1 |
| `POST /synthetic-data/streams/{operation}/cancel` | 0 |

### repository

Console preferences and small objects scoped system, org or user: no root holds them.

The 6 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /repository/objects/{scope}/{scope_id}/{namespace}` | ui 2 |
| `GET /repository/objects/{scope}/{scope_id}/{namespace}/{key}` | ui 2 |
| `PUT /repository/objects/{scope}/{scope_id}/{namespace}/{key}` | ui 2 |
| `DELETE /repository/objects/{scope}/{scope_id}/{namespace}/{key}` | ui 2 |
| `GET /repository/preferences` | ui 2 |
| `PATCH /repository/preferences` | ui 2 |

### services-overlap

ServiceConfigRegistry overlaps the apps router's instance config: merge into `deployment/apps/{app}/instances/{instance}`, or retire.

The 6 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /services` | infra 1 |
| `POST /services/seed` | 0 |
| `GET /services/{service}/{instance}` | 0 |
| `PUT /services/{service}/{instance}` | 0 |
| `DELETE /services/{service}/{instance}` | 0 |
| `POST /services/{service}/{instance}/validate` | 0 |

### alert-destinations

Alert destinations are deployment-wide, optionally bound to a hunt: under `orgs/{org}` with alerts, or deployment-wide.

The 5 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /alerts/destinations` | ui 2 |
| `POST /alerts/destinations` | ui 2 |
| `GET /alerts/destinations/{name}` | ui 3 |
| `PUT /alerts/destinations/{name}` | ui 3 |
| `DELETE /alerts/destinations/{name}` | ui 3 |

### derived-schemas

A derived schema's base is not in its path today, and nesting under `schemas/{schema}/derived` needs it there.

The 5 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /schemas/definitions/derived` | 0 |
| `GET /schemas/definitions/derived/{schema_path}` | ui 1 |
| `POST /schemas/definitions/derived/{schema_path}` | ui 1 |
| `PUT /schemas/definitions/derived/{schema_path}` | ui 1 |
| `DELETE /schemas/definitions/derived/{schema_path}` | ui 1 |

### helm-vars

Generic overlay-var CRUD: under `governance/settings`, under `deployment`, or retired once apps and backing services cover it.

The 4 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /helm/files` | ui 2 |
| `GET /helm/files/{name}/vars` | ui 2 |
| `PUT /helm/files/{name}/vars/{path}` | ui 2 |
| `DELETE /helm/files/{name}/vars/{path}` | ui 2 |

### overlays

Backing-service overlay files: under `deployment/backing-services/{service}`, which needs each overlay's service, or a collection of their own.

The 4 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /backing-services/overlays` | 0 |
| `GET /backing-services/overlays/{name}/vars` | 0 |
| `PUT /backing-services/overlays/{name}/vars/{path}` | ui 2 |
| `DELETE /backing-services/overlays/{name}/vars/{path}` | ui 2 |

### accounts-me

The caller's own account: an `identity/accounts/me` alias, or an `identity/me` singleton beside the frozen `auth/me`.

The 3 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /auth/accounts/me` | ui 2 |
| `PUT /auth/accounts/me` | ui 2 |
| `POST /auth/accounts/reset-password` | ui 2 |

### clickhouse-cloud

ClickHouse Cloud status, start and stop: actions on `deployment/backing-services/{service}`, or a singleton of their own.

The 3 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /system/clickhouse-cloud` | ui 3 |
| `POST /system/clickhouse-cloud/start` | ui 2 |
| `POST /system/clickhouse-cloud/stop` | ui 2 |

### fieldmap-defaults

Default field maps belong to no source: an `ingest/field-maps/{field_map}` collection, or another root.

The 3 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /field-maps` | ui 2, infra 1 |
| `POST /field-maps` | ui 2, infra 1 |
| `GET /field-maps/{standard}` | ui 2 |

### gitops-classes

The resource-class enumeration generated clients build their selects from: no root holds it.

The 3 operations this question holds:

| Operation | Consumers |
| --- | ---: |
| `GET /gitops/classes` | 0 |
| `GET /gitops/classes/{cls}/resources` | 0 |
| `GET /gitops/classes/{cls}/resources/{name}/vars` | 0 |

### samples

Sample tasks: fold into `system/operations/{operation}` with the result inline, or keep a collection of their own.

The 3 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `POST /sample` | infra 1 |
| `GET /samples` | infra 1 |
| `GET /samples/{task_id}` | 0 |

### client-config

The console's runtime bootstrap: `system/client-config`, or where the console first reads it.

The 2 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /config/client` | ui 2, infra 1 |
| `GET /config/features` | ui 2 |

### hyperdx

The Search reads for the caller's org: under `orgs/{org}`, or a root of their own.

The 2 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /hyperdx/connection` | 0 |
| `GET /hyperdx/sources` | ui 1 |

### lifecycle

Lifecycle state covers apps and backing services: an action on each, or a collection of its own.

The 2 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /lifecycle` | ui 3, infra 1 |
| `POST /lifecycle/{name}` | ui 2 |

### pipeline-templates

Whether these Vector templates are what the `pipelines/{pipeline}` root holds.

The 2 operations this question holds:

| Operation | Consumers |
| --- | ---: |
| `POST /pipeline/build` | 0 |
| `GET /pipeline/templates` | 0 |

### source-schema-overlap

Overlaps the sources router's own route for the same source: merge into it, or keep both.

The 2 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `POST /schemas/{source_name}/build` | 0 |
| `GET /schemas/{source_name}/columns` | ui 1 |

### usage-scope

Usage reads the whole deployment or one org, and `orgs/{org}/usage` covers only the second.

The 2 operations this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /usage` | infra 1 |
| `GET /usage/overview` | ui 5 |

### defaults-apply

The action's name is the apply verb, which `PUT /system/defaults` takes.

The 1 operation this question holds:

| Operation | Consumers |
| --- | --- |
| `POST /system/defaults/apply` | ui 2 |

### deployment-facts

What this deployment runs: the `deployment` singleton's own read, kept for the Big Dial, or a read beside it.

The 1 operation this question holds:

| Operation | Consumers |
| --- | --- |
| `GET /system/deployment` | ui 2, infra 2 |

## Not in the schema

The 1 operation the engine serves that `openapi.json` leaves out, so the plan holds no row for it:

| Operation | Consumers |
| --- | ---: |
| `GET /operations/{operation}/stream` | 0 |
