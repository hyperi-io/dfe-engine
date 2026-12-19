# API route map

Where each engine API operation goes in the resource hierarchy. `scripts/route_map.py` generates this page from the engine's routes, `scripts/route-plan.toml` and `scripts/route-consumers.json`: change those and run `uv run python scripts/generate_openapi.py`, never this page.

One row per operation the engine serves today. **New** is where it goes, and its operation id, `dfe` CLI command and MCP tool all come from that path. An MCP tool exists only for an operation that opts in. **Consumers** counts the files in each repo that name the old path, whatever the method (ui = dfe-ui 8c5e6a4a5bbe, infra = dfe-infra a235b788df2a, docker = dfe-docker 4ba5d7ab78f7, cli = dfe-engine 80f738fbc544). Every path is below `/api/v1`.

## Summary

The 341 operations, by what happens to each:

| Status | Operations | Meaning |
| --- | ---: | --- |
| moved | 88 | A new path, method or both |
| merged into | 10 | Folded into the operation **New** names |
| unchanged | 44 | Same method and path |
| frozen | 57 | Kept as it is |
| decide | 142 | Not placed yet: see its question |
| removed | 0 | Gone, with nothing in its place |
| total | 341 | - |

## Questions

The 26 open questions, with the operations each holds:

| Question | Operations |
| --- | ---: |
| [apps-depth](#apps-depth) | 22 |
| [detection-rules](#detection-rules) | 20 |
| [groups-scope](#groups-scope) | 11 |
| [compute-helpers](#compute-helpers) | 8 |
| [hunts-orgs](#hunts-orgs) | 8 |
| [synthetic-data](#synthetic-data) | 7 |
| [queries](#queries) | 6 |
| [repository](#repository) | 6 |
| [services-overlap](#services-overlap) | 6 |
| [alert-destinations](#alert-destinations) | 5 |
| [derived-schemas](#derived-schemas) | 5 |
| [fieldmap-defaults](#fieldmap-defaults) | 4 |
| [helm-vars](#helm-vars) | 4 |
| [overlays](#overlays) | 4 |
| [accounts-me](#accounts-me) | 3 |
| [clickhouse-cloud](#clickhouse-cloud) | 3 |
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
| `GET /apps/{service}/{instance}` | `GET /deployment/apps/{app}/instances/{instance}` | moved | ui 2 |
| `DELETE /apps/{service}/{instance}` | `DELETE /deployment/apps/{app}/instances/{instance}` | moved | ui 2 |
| `GET /backing-services` | `GET /deployment/backing-services` | moved | ui 2, infra 1 |
| `GET /backing-services/{service}` | `GET /deployment/backing-services/{service}` | moved | 0 |
| `GET /deployment/admin-links` | `GET /deployment/admin-links` | unchanged | ui 3, infra 1 |
| `GET /kafka/topics` | `GET /deployment/topics` | moved | infra 1 |
| `POST /kafka/topics/ensure` | `POST /deployment/topics/ensure` | moved | 0 |
| `POST /kafka/topics/remove` | `POST /deployment/topics/remove` | moved | 0 |
| `POST /kafka/topics/update` | `POST /deployment/topics/update` | moved | 0 |

Notes:

1. One contract per app image, so a singleton under the app.
2. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).

The operation id, CLI command and MCP tool of each new path under deployment:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `DELETE /deployment/apps/{app}/instances/{instance}` | `deployment.apps.instances.delete` | `dfe deployment apps instances delete` | `dfe_deployment_apps_instances_delete` |
| `GET /deployment/admin-links` | `deployment.admin-links.list` | `dfe deployment admin-links list` | `dfe_deployment_admin_links_list` |
| `GET /deployment/apps/{app}/contract` | `deployment.apps.contract.get` | `dfe deployment apps contract get` | `dfe_deployment_apps_contract_get` |
| `GET /deployment/apps/{app}/instances/{instance}` | `deployment.apps.instances.get` | `dfe deployment apps instances get` | `dfe_deployment_apps_instances_get` |
| `GET /deployment/apps` | `deployment.apps.list` | `dfe deployment apps list` | `dfe_deployment_apps_list` |
| `GET /deployment/backing-services/{service}` | `deployment.backing-services.get` | `dfe deployment backing-services get` | `dfe_deployment_backing_services_get` |
| `GET /deployment/backing-services` | `deployment.backing-services.list` | `dfe deployment backing-services list` | `dfe_deployment_backing_services_list` |
| `GET /deployment/topics` | `deployment.topics.list` | `dfe deployment topics list` | `dfe_deployment_topics_list` |
| `POST /deployment/topics/ensure` | `deployment.topics.ensure` | `dfe deployment topics ensure` | `dfe_deployment_topics_ensure` |
| `POST /deployment/topics/remove` | `deployment.topics.remove` | `dfe deployment topics remove` | `dfe_deployment_topics_remove` |
| `POST /deployment/topics/update` | `deployment.topics.update` | `dfe deployment topics update` | `dfe_deployment_topics_update` |
| `PUT /deployment/apps/{app}/instances/{instance}` | `deployment.apps.instances.apply` | `dfe deployment apps instances apply` | `dfe_deployment_apps_instances_apply` |

## governance

<details>
<summary>The routing of the 28 operations under governance</summary>

28 operations under governance, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /gitops/auto-merge` | `GET /governance/settings/{setting}` | moved [1] | ui 3 |
| `PUT /gitops/auto-merge` | `PUT /governance/settings/{setting}` | moved [1] | ui 3 |
| `GET /gitops/log` | `GET /governance/changes` | moved [2] | ui 2 |
| `GET /governance/actions` | `GET /governance/actions` | unchanged | ui 2 |
| `GET /governance/actions/{name}` | `GET /governance/actions/{action}` | moved [3] | ui 2 |
| `POST /governance/actions/{name}/invoke` | `POST /governance/actions/{action}/invoke` | moved [3] | ui 3 |
| `POST /governance/admin/actions` | `PUT /governance/actions/{action}` | moved [4] | ui 3 |
| `POST /governance/admin/actions/validate` | `PUT /governance/actions/{action}` | merged into [5] | 0 |
| `DELETE /governance/admin/actions/{name}` | `DELETE /governance/actions/{action}` | moved | ui 3 |
| `POST /governance/admin/policies` | `PUT /governance/policies/{policy}` | moved [4] | ui 2 |
| `DELETE /governance/admin/policies/{name}` | `DELETE /governance/policies/{policy}` | moved | ui 2 |
| `POST /governance/ch-rbac/reconcile` | `POST /governance/ch-rbac/reconcile` | unchanged | ui 2 |
| `GET /governance/policies` | `GET /governance/policies` | unchanged | ui 2 |
| `GET /governance/policies/{name}` | `GET /governance/policies/{policy}` | moved [3] | ui 2 |
| `GET /library` | `GET /governance/library` | moved | ui 3, infra 1 |
| `POST /library` | `PUT /governance/library/{item}` | moved [4] | ui 3, infra 1 |
| `GET /library/kinds` | `GET /governance/library/kinds` | moved | ui 2 |
| `GET /library/{artifact}` | `GET /governance/library/{item}` | moved | ui 2 |
| `PATCH /library/{artifact}` | `PUT /governance/library/{item}` | merged into [6] | ui 2 |
| `DELETE /library/{artifact}` | `DELETE /governance/library/{item}` | moved | ui 2 |
| `POST /library/{artifact}/rollback` | `POST /governance/library/{item}/rollback` | moved | ui 2 |
| `PUT /library/{artifact}/state` | `PUT /governance/library/{item}/state` | moved | ui 2 |
| `PUT /library/{artifact}/tags/{tag}` | `PUT /governance/library/{item}/tags/{tag}` | moved | ui 2 |
| `DELETE /library/{artifact}/tags/{tag}` | `DELETE /governance/library/{item}/tags/{tag}` | moved | ui 2 |
| `GET /library/{artifact}/usage` | `GET /governance/library/{item}/usage` | moved | ui 2 |
| `GET /library/{artifact}/versions` | `GET /governance/library/{item}/versions` | moved | ui 2 |
| `POST /library/{artifact}/versions` | `POST /governance/library/{item}/versions` | moved | ui 2 |
| `GET /library/{artifact}/versions/{version}` | `GET /governance/library/{item}/versions/{version}` | moved | ui 2 |

Notes:

1. Auto-merge is one of the governance settings.
2. The gitops log is the change history.
3. Same URL: the path parameter is renamed.
4. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
5. Validation is the apply with `dry_run=true`.
6. PATCH folds into the apply, which takes the whole desired state.

</details>

<details>
<summary>The identity of each new path under governance</summary>

The operation id, CLI command and MCP tool of each new path under governance:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `DELETE /governance/actions/{action}` | `governance.actions.delete` | `dfe governance actions delete` | `dfe_governance_actions_delete` |
| `DELETE /governance/library/{item}/tags/{tag}` | `governance.library.tags.delete` | `dfe governance library tags delete` | `dfe_governance_library_tags_delete` |
| `DELETE /governance/library/{item}` | `governance.library.delete` | `dfe governance library delete` | `dfe_governance_library_delete` |
| `DELETE /governance/policies/{policy}` | `governance.policies.delete` | `dfe governance policies delete` | `dfe_governance_policies_delete` |
| `GET /governance/actions/{action}` | `governance.actions.get` | `dfe governance actions get` | `dfe_governance_actions_get` |
| `GET /governance/actions` | `governance.actions.list` | `dfe governance actions list` | `dfe_governance_actions_list` |
| `GET /governance/changes` | `governance.changes.list` | `dfe governance changes list` | `dfe_governance_changes_list` |
| `GET /governance/library/kinds` | `governance.library.kinds` | `dfe governance library kinds` | `dfe_governance_library_kinds` |
| `GET /governance/library/{item}/usage` | `governance.library.usage.get` | `dfe governance library usage get` | `dfe_governance_library_usage_get` |
| `GET /governance/library/{item}/versions/{version}` | `governance.library.versions.get` | `dfe governance library versions get` | `dfe_governance_library_versions_get` |
| `GET /governance/library/{item}/versions` | `governance.library.versions.list` | `dfe governance library versions list` | `dfe_governance_library_versions_list` |
| `GET /governance/library/{item}` | `governance.library.get` | `dfe governance library get` | `dfe_governance_library_get` |
| `GET /governance/library` | `governance.library.list` | `dfe governance library list` | `dfe_governance_library_list` |
| `GET /governance/policies/{policy}` | `governance.policies.get` | `dfe governance policies get` | `dfe_governance_policies_get` |
| `GET /governance/policies` | `governance.policies.list` | `dfe governance policies list` | `dfe_governance_policies_list` |
| `GET /governance/settings/{setting}` | `governance.settings.get` | `dfe governance settings get` | `dfe_governance_settings_get` |
| `POST /governance/actions/{action}/invoke` | `governance.actions.invoke` | `dfe governance actions invoke` | `dfe_governance_actions_invoke` |
| `POST /governance/ch-rbac/reconcile` | `governance.ch-rbac.reconcile` | `dfe governance ch-rbac reconcile` | `dfe_governance_ch_rbac_reconcile` |
| `POST /governance/library/{item}/rollback` | `governance.library.rollback` | `dfe governance library rollback` | `dfe_governance_library_rollback` |
| `POST /governance/library/{item}/versions` | `governance.library.versions.create` | `dfe governance library versions create` | `dfe_governance_library_versions_create` |
| `PUT /governance/actions/{action}` | `governance.actions.apply` | `dfe governance actions apply` | `dfe_governance_actions_apply` |
| `PUT /governance/library/{item}/state` | `governance.library.state.apply` | `dfe governance library state apply` | `dfe_governance_library_state_apply` |
| `PUT /governance/library/{item}/tags/{tag}` | `governance.library.tags.apply` | `dfe governance library tags apply` | `dfe_governance_library_tags_apply` |
| `PUT /governance/library/{item}` | `governance.library.apply` | `dfe governance library apply` | `dfe_governance_library_apply` |
| `PUT /governance/policies/{policy}` | `governance.policies.apply` | `dfe governance policies apply` | `dfe_governance_policies_apply` |
| `PUT /governance/settings/{setting}` | `governance.settings.apply` | `dfe governance settings apply` | `dfe_governance_settings_apply` |

</details>

## identity

<details>
<summary>The routing of the 31 operations under identity</summary>

31 operations under identity, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /auth/accounts` | `GET /identity/accounts` | moved | ui 2, cli 1 |
| `POST /auth/accounts` | `PUT /identity/accounts/{account}` | merged into [1] | ui 2, cli 1 |
| `GET /auth/accounts/availability` | `PUT /identity/accounts/{account}` | merged into [2] | 0 |
| `GET /auth/accounts/{username}` | `GET /identity/accounts/{account}` | moved | ui 2 |
| `PUT /auth/accounts/{username}` | `PUT /identity/accounts/{account}` | moved | ui 2 |
| `DELETE /auth/accounts/{username}` | `DELETE /identity/accounts/{account}` | moved | ui 2 |
| `GET /auth/accounts/{username}/attributes` | `GET /identity/accounts/{account}/attributes` | moved | 0 |
| `PUT /auth/accounts/{username}/attributes` | `PUT /identity/accounts/{account}/attributes` | moved | 0 |
| `GET /auth/accounts/{username}/git-status` | `GET /identity/accounts/{account}/git-status` | moved | 0 |
| `DELETE /auth/accounts/{username}/identities/{key}` | `DELETE /identity/accounts/{account}/identities/{identity}` | moved | 0 |
| `POST /auth/accounts/{username}/reset-password` | `POST /identity/accounts/{account}/reset-password` | moved | ui 2 |
| `POST /auth/accounts/{username}/rotate-password` | `POST /identity/accounts/{account}/rotate-password` | moved | 0 |
| `GET /auth/accounts/{username}/sensitive-attributes` | `GET /identity/accounts/{account}/sensitive-attributes` | moved | 0 |
| `PUT /auth/accounts/{username}/sensitive-attributes` | `PUT /identity/accounts/{account}/sensitive-attributes` | moved | 0 |
| `GET /auth/api-keys` | `GET /identity/api-keys` | moved | ui 2 |
| `POST /auth/api-keys` | `POST /identity/api-keys` | moved | ui 2 |
| `DELETE /auth/api-keys/{short_token}` | `DELETE /identity/api-keys/{key}` | moved | ui 2 |
| `GET /auth/oidc-providers` | `GET /identity/oidc-providers` | moved | ui 2 |
| `POST /auth/oidc-providers` | `PUT /identity/oidc-providers/{provider}` | merged into [1] | ui 2 |
| `GET /auth/oidc-providers/{name}` | `GET /identity/oidc-providers/{provider}` | moved | ui 2 |
| `PUT /auth/oidc-providers/{name}` | `PUT /identity/oidc-providers/{provider}` | moved | ui 2 |
| `DELETE /auth/oidc-providers/{name}` | `DELETE /identity/oidc-providers/{provider}` | moved | ui 2 |
| `POST /auth/oidc-providers/{name}/sync` | `POST /identity/oidc-providers/{provider}/sync` | moved | ui 2 |
| `GET /auth/oidc-providers/{name}/test` | `GET /identity/oidc-providers/{provider}/test` | moved | ui 2 |
| `GET /auth/oidc-providers/{name}/verify-login` | `GET /identity/oidc-providers/{provider}/verify-login` | moved | ui 2 |
| `GET /auth/roles` | `GET /identity/roles` | moved | ui 2 |
| `POST /auth/roles` | `PUT /identity/roles/{role}` | merged into [1] | ui 2 |
| `GET /auth/roles/scopes` | `GET /identity/roles/scopes` | moved | ui 2 |
| `GET /auth/roles/{name}` | `GET /identity/roles/{role}` | moved | ui 2 |
| `PUT /auth/roles/{name}` | `PUT /identity/roles/{role}` | moved | ui 2 |
| `DELETE /auth/roles/{name}` | `DELETE /identity/roles/{role}` | moved | ui 2 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. Validation is the apply with `dry_run=true`.

</details>

<details>
<summary>The identity of each new path under identity</summary>

The operation id, CLI command and MCP tool of each new path under identity:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `DELETE /identity/accounts/{account}/identities/{identity}` | `identity.accounts.identities.delete` | `dfe identity accounts identities delete` | `dfe_identity_accounts_identities_delete` |
| `DELETE /identity/accounts/{account}` | `identity.accounts.delete` | `dfe identity accounts delete` | `dfe_identity_accounts_delete` |
| `DELETE /identity/api-keys/{key}` | `identity.api-keys.delete` | `dfe identity api-keys delete` | `dfe_identity_api_keys_delete` |
| `DELETE /identity/oidc-providers/{provider}` | `identity.oidc-providers.delete` | `dfe identity oidc-providers delete` | `dfe_identity_oidc_providers_delete` |
| `DELETE /identity/roles/{role}` | `identity.roles.delete` | `dfe identity roles delete` | `dfe_identity_roles_delete` |
| `GET /identity/accounts/{account}/attributes` | `identity.accounts.attributes.get` | `dfe identity accounts attributes get` | `dfe_identity_accounts_attributes_get` |
| `GET /identity/accounts/{account}/git-status` | `identity.accounts.git-status` | `dfe identity accounts git-status` | `dfe_identity_accounts_git_status` |
| `GET /identity/accounts/{account}/sensitive-attributes` | `identity.accounts.sensitive-attributes.get` | `dfe identity accounts sensitive-attributes get` | `dfe_identity_accounts_sensitive_attributes_get` |
| `GET /identity/accounts/{account}` | `identity.accounts.get` | `dfe identity accounts get` | `dfe_identity_accounts_get` |
| `GET /identity/accounts` | `identity.accounts.list` | `dfe identity accounts list` | `dfe_identity_accounts_list` |
| `GET /identity/api-keys` | `identity.api-keys.list` | `dfe identity api-keys list` | `dfe_identity_api_keys_list` |
| `GET /identity/oidc-providers/{provider}/test` | `identity.oidc-providers.test` | `dfe identity oidc-providers test` | `dfe_identity_oidc_providers_test` |
| `GET /identity/oidc-providers/{provider}/verify-login` | `identity.oidc-providers.verify-login` | `dfe identity oidc-providers verify-login` | `dfe_identity_oidc_providers_verify_login` |
| `GET /identity/oidc-providers/{provider}` | `identity.oidc-providers.get` | `dfe identity oidc-providers get` | `dfe_identity_oidc_providers_get` |
| `GET /identity/oidc-providers` | `identity.oidc-providers.list` | `dfe identity oidc-providers list` | `dfe_identity_oidc_providers_list` |
| `GET /identity/roles/scopes` | `identity.roles.scopes` | `dfe identity roles scopes` | `dfe_identity_roles_scopes` |
| `GET /identity/roles/{role}` | `identity.roles.get` | `dfe identity roles get` | `dfe_identity_roles_get` |
| `GET /identity/roles` | `identity.roles.list` | `dfe identity roles list` | `dfe_identity_roles_list` |
| `POST /identity/accounts/{account}/reset-password` | `identity.accounts.reset-password` | `dfe identity accounts reset-password` | `dfe_identity_accounts_reset_password` |
| `POST /identity/accounts/{account}/rotate-password` | `identity.accounts.rotate-password` | `dfe identity accounts rotate-password` | `dfe_identity_accounts_rotate_password` |
| `POST /identity/api-keys` | `identity.api-keys.create` | `dfe identity api-keys create` | `dfe_identity_api_keys_create` |
| `POST /identity/oidc-providers/{provider}/sync` | `identity.oidc-providers.sync` | `dfe identity oidc-providers sync` | `dfe_identity_oidc_providers_sync` |
| `PUT /identity/accounts/{account}/attributes` | `identity.accounts.attributes.apply` | `dfe identity accounts attributes apply` | `dfe_identity_accounts_attributes_apply` |
| `PUT /identity/accounts/{account}/sensitive-attributes` | `identity.accounts.sensitive-attributes.apply` | `dfe identity accounts sensitive-attributes apply` | `dfe_identity_accounts_sensitive_attributes_apply` |
| `PUT /identity/accounts/{account}` | `identity.accounts.apply` | `dfe identity accounts apply` | `dfe_identity_accounts_apply` |
| `PUT /identity/oidc-providers/{provider}` | `identity.oidc-providers.apply` | `dfe identity oidc-providers apply` | `dfe_identity_oidc_providers_apply` |
| `PUT /identity/roles/{role}` | `identity.roles.apply` | `dfe identity roles apply` | `dfe_identity_roles_apply` |

</details>

## ingest

6 operations under ingest, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /ingest/compat` | `GET /ingest/compat` | unchanged | 0 |
| `PUT /ingest/compat` | `PUT /ingest/compat` | unchanged | 0 |
| `GET /ingest/compat-profiles` | `GET /ingest/compat-profiles` | unchanged | 0 |
| `GET /ingest/compat-profiles/{profile}` | `GET /ingest/compat-profiles/{profile}` | unchanged | 0 |
| `GET /ingest/rules` | `GET /ingest/rules` | unchanged | 0 |
| `POST /ingest/rules/order` | `POST /ingest/rules/order` | unchanged | 0 |

The operation id, CLI command and MCP tool of each new path under ingest:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `GET /ingest/compat-profiles/{profile}` | `ingest.compat-profiles.get` | `dfe ingest compat-profiles get` | `dfe_ingest_compat_profiles_get` |
| `GET /ingest/compat-profiles` | `ingest.compat-profiles.list` | `dfe ingest compat-profiles list` | `dfe_ingest_compat_profiles_list` |
| `GET /ingest/compat` | `ingest.compat.get` | `dfe ingest compat get` | `dfe_ingest_compat_get` |
| `GET /ingest/rules` | `ingest.rules.list` | `dfe ingest rules list` | `dfe_ingest_rules_list` |
| `POST /ingest/rules/order` | `ingest.rules.order` | `dfe ingest rules order` | `dfe_ingest_rules_order` |
| `PUT /ingest/compat` | `ingest.compat.apply` | `dfe ingest compat apply` | `dfe_ingest_compat_apply` |

## operations

3 operations under operations, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | ---: |
| `GET /operations` | `GET /operations` | unchanged [1] | 0 |
| `GET /operations/{operation}` | `GET /operations/{operation}` | unchanged [1] | 0 |
| `POST /operations/{operation}/cancel` | `POST /operations/{operation}/cancel` | unchanged [1] | 0 |

Notes:

1. Background tasks are operations (AIP-151).

The operation id, CLI command and MCP tool of each new path under operations:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `GET /operations/{operation}` | `operations.get` | `dfe operations get` | `dfe_operations_get` |
| `GET /operations` | `operations.list` | `dfe operations list` | `dfe_operations_list` |
| `POST /operations/{operation}/cancel` | `operations.cancel` | `dfe operations cancel` | `dfe_operations_cancel` |

## orgs

11 operations under orgs, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /orgs` | `GET /orgs` | unchanged | ui 5, infra 1, cli 1 |
| `POST /orgs` | `PUT /orgs/{org}` | merged into [1] | ui 5, infra 1, cli 1 |
| `GET /orgs/available-ids` | `GET /orgs/available-ids` | unchanged | 0 |
| `GET /orgs/{name}` | `GET /orgs/{org}` | moved [2] | ui 3 |
| `PUT /orgs/{name}` | `PUT /orgs/{org}` | moved [2] | ui 3 |
| `DELETE /orgs/{name}` | `DELETE /orgs/{org}` | moved [2] | ui 3 |
| `GET /orgs/{org}/ingest-credentials` | `GET /orgs/{org}/ingest-credentials` | unchanged | 0 |
| `GET /orgs/{org}/ingest-credentials/{credential}` | `GET /orgs/{org}/ingest-credentials/{credential}` | unchanged | 0 |
| `PUT /orgs/{org}/ingest-credentials/{credential}` | `PUT /orgs/{org}/ingest-credentials/{credential}` | unchanged | 0 |
| `DELETE /orgs/{org}/ingest-credentials/{credential}` | `DELETE /orgs/{org}/ingest-credentials/{credential}` | unchanged | 0 |
| `POST /orgs/{org}/ingest-credentials/{credential}/rotate` | `POST /orgs/{org}/ingest-credentials/{credential}/rotate` | unchanged | 0 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. Same URL: the path parameter is renamed.

The operation id, CLI command and MCP tool of each new path under orgs:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `DELETE /orgs/{org}/ingest-credentials/{credential}` | `orgs.ingest-credentials.delete` | `dfe orgs ingest-credentials delete` | `dfe_orgs_ingest_credentials_delete` |
| `DELETE /orgs/{org}` | `orgs.delete` | `dfe orgs delete` | `dfe_orgs_delete` |
| `GET /orgs/available-ids` | `orgs.available-ids` | `dfe orgs available-ids` | `dfe_orgs_available_ids` |
| `GET /orgs/{org}/ingest-credentials/{credential}` | `orgs.ingest-credentials.get` | `dfe orgs ingest-credentials get` | `dfe_orgs_ingest_credentials_get` |
| `GET /orgs/{org}/ingest-credentials` | `orgs.ingest-credentials.list` | `dfe orgs ingest-credentials list` | `dfe_orgs_ingest_credentials_list` |
| `GET /orgs/{org}` | `orgs.get` | `dfe orgs get` | `dfe_orgs_get` |
| `GET /orgs` | `orgs.list` | `dfe orgs list` | `dfe_orgs_list` |
| `POST /orgs/{org}/ingest-credentials/{credential}/rotate` | `orgs.ingest-credentials.rotate` | `dfe orgs ingest-credentials rotate` | `dfe_orgs_ingest_credentials_rotate` |
| `PUT /orgs/{org}/ingest-credentials/{credential}` | `orgs.ingest-credentials.apply` | `dfe orgs ingest-credentials apply` | `dfe_orgs_ingest_credentials_apply` |
| `PUT /orgs/{org}` | `orgs.apply` | `dfe orgs apply` | `dfe_orgs_apply` |

## schemas

11 operations under schemas, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /schemas` | `GET /schemas` | unchanged | ui 2, infra 1 |
| `POST /schemas/definitions/{schema_path}` | `PUT /schemas/{schema}` | moved [1] | ui 5 |
| `PATCH /schemas/definitions/{schema_path}` | `PUT /schemas/{schema}` | merged into [2] | ui 5 |
| `DELETE /schemas/definitions/{schema_path}` | `DELETE /schemas/{schema}` | moved | ui 5 |
| `GET /schemas/definitions/{schema_path}/export` | `GET /schemas/{schema}/export` | moved | 0 |
| `POST /schemas/definitions/{schema_path}/versions` | `POST /schemas/{schema}/versions` | moved | ui 2 |
| `GET /schemas/definitions/{schema_path}/versions/columns` | `GET /schemas/{schema}/versions/columns` | moved | ui 3 |
| `DELETE /schemas/definitions/{schema_path}/versions/{version}` | `DELETE /schemas/{schema}/versions/{version}` | moved | ui 2 |
| `POST /schemas/elastic-converter` | `POST /schemas/elastic-converter` | unchanged | ui 2 |
| `POST /schemas/import` | `POST /schemas/import` | unchanged | 0 |
| `GET /schemas/vocabulary` | `GET /schemas/vocabulary` | unchanged | 0 |

Notes:

1. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
2. PATCH folds into the apply, which takes the whole desired state.

The operation id, CLI command and MCP tool of each new path under schemas:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `DELETE /schemas/{schema}/versions/{version}` | `schemas.versions.delete` | `dfe schemas versions delete` | `dfe_schemas_versions_delete` |
| `DELETE /schemas/{schema}` | `schemas.delete` | `dfe schemas delete` | `dfe_schemas_delete` |
| `GET /schemas/vocabulary` | `schemas.vocabulary` | `dfe schemas vocabulary` | `dfe_schemas_vocabulary` |
| `GET /schemas/{schema}/export` | `schemas.export` | `dfe schemas export` | `dfe_schemas_export` |
| `GET /schemas/{schema}/versions/columns` | `schemas.versions.columns` | `dfe schemas versions columns` | `dfe_schemas_versions_columns` |
| `GET /schemas` | `schemas.list` | `dfe schemas list` | `dfe_schemas_list` |
| `POST /schemas/elastic-converter` | `schemas.elastic-converter` | `dfe schemas elastic-converter` | `dfe_schemas_elastic_converter` |
| `POST /schemas/import` | `schemas.import` | `dfe schemas import` | `dfe_schemas_import` |
| `POST /schemas/{schema}/versions` | `schemas.versions.create` | `dfe schemas versions create` | `dfe_schemas_versions_create` |
| `PUT /schemas/{schema}` | `schemas.apply` | `dfe schemas apply` | `dfe_schemas_apply` |

## sources

<details>
<summary>The routing of the 29 operations under sources</summary>

29 operations under sources, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /field-maps/{standard}/{source}` | `GET /sources/{source}/field-maps/{field_map}` | moved | ui 2 |
| `DELETE /field-maps/{standard}/{source}` | `DELETE /sources/{source}/field-maps/{field_map}` | moved | ui 2 |
| `GET /schemas/{source_name}/json-paths` | `GET /sources/{source}/json-paths` | moved | ui 3 |
| `POST /schemas/{source_name}/promote-field` | `POST /sources/{source}/promote-field` | moved | ui 3 |
| `GET /schemas/{source_name}/sample-rows` | `GET /sources/{source}/sample-rows` | moved | ui 2 |
| `GET /sources` | `GET /sources` | unchanged | ui 5, infra 4, docker 1 |
| `POST /sources` | `PUT /sources/{source}` | merged into [1] | ui 5, infra 4, docker 1 |
| `POST /sources/bulk` | `POST /sources/bulk` | unchanged | ui 2 |
| `GET /sources/catalogue` | `GET /sources/catalogue` | unchanged | ui 2 |
| `GET /sources/catalogue-tags` | `GET /sources/catalogue-tags` | unchanged | 0 |
| `GET /sources/engines` | `GET /sources/engines` | unchanged | ui 2 |
| `POST /sources/from-catalogue` | `POST /sources/from-catalogue` | unchanged | ui 2 |
| `POST /sources/import` | `POST /sources/import` | unchanged | 0 |
| `POST /sources/reconcile-apps` | `POST /sources/reconcile-apps` | unchanged | 0 |
| `POST /sources/seed` | `POST /sources/seed` | unchanged | ui 2 |
| `GET /sources/{name}` | `GET /sources/{source}` | moved [2] | ui 8, infra 2, docker 1 |
| `PUT /sources/{name}` | `PUT /sources/{source}` | moved [2] | ui 8, infra 2, docker 1 |
| `PATCH /sources/{name}` | `PUT /sources/{source}` | merged into [3] | ui 8, infra 2, docker 1 |
| `DELETE /sources/{name}` | `DELETE /sources/{source}` | moved [2] | ui 8, infra 2, docker 1 |
| `POST /sources/{name}/build` | `POST /sources/{source}/build` | moved [2] | ui 2 |
| `GET /sources/{name}/columns` | `GET /sources/{source}/columns` | moved [2] | ui 2 |
| `POST /sources/{name}/deploy` | `POST /sources/{source}/deploy` | moved [2] | ui 4, infra 1 |
| `GET /sources/{name}/export` | `GET /sources/{source}/export` | moved [2] | 0 |
| `GET /sources/{name}/flow` | `GET /sources/{source}/flow` | moved [2] | ui 2 |
| `GET /sources/{name}/lag` | `GET /sources/{source}/lag` | moved [2] | 0 |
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
<summary>The identity of each new path under sources</summary>

The operation id, CLI command and MCP tool of each new path under sources:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `DELETE /sources/{source}/field-maps/{field_map}` | `sources.field-maps.delete` | `dfe sources field-maps delete` | `dfe_sources_field_maps_delete` |
| `DELETE /sources/{source}` | `sources.delete` | `dfe sources delete` | `dfe_sources_delete` |
| `GET /sources/catalogue-tags` | `sources.catalogue-tags` | `dfe sources catalogue-tags` | `dfe_sources_catalogue_tags` |
| `GET /sources/catalogue` | `sources.catalogue` | `dfe sources catalogue` | `dfe_sources_catalogue` |
| `GET /sources/engines` | `sources.engines` | `dfe sources engines` | `dfe_sources_engines` |
| `GET /sources/{source}/columns` | `sources.columns.list` | `dfe sources columns list` | `dfe_sources_columns_list` |
| `GET /sources/{source}/export` | `sources.export` | `dfe sources export` | `dfe_sources_export` |
| `GET /sources/{source}/field-maps/{field_map}` | `sources.field-maps.get` | `dfe sources field-maps get` | `dfe_sources_field_maps_get` |
| `GET /sources/{source}/flow` | `sources.flow` | `dfe sources flow` | `dfe_sources_flow` |
| `GET /sources/{source}/json-paths` | `sources.json-paths` | `dfe sources json-paths` | `dfe_sources_json_paths` |
| `GET /sources/{source}/lag` | `sources.lag` | `dfe sources lag` | `dfe_sources_lag` |
| `GET /sources/{source}/sample-rows` | `sources.sample-rows` | `dfe sources sample-rows` | `dfe_sources_sample_rows` |
| `GET /sources/{source}/signals` | `sources.signals` | `dfe sources signals` | `dfe_sources_signals` |
| `GET /sources/{source}/versions/{version}` | `sources.versions.get` | `dfe sources versions get` | `dfe_sources_versions_get` |
| `GET /sources/{source}` | `sources.get` | `dfe sources get` | `dfe_sources_get` |
| `GET /sources` | `sources.list` | `dfe sources list` | `dfe_sources_list` |
| `POST /sources/bulk` | `sources.bulk` | `dfe sources bulk` | `dfe_sources_bulk` |
| `POST /sources/from-catalogue` | `sources.from-catalogue` | `dfe sources from-catalogue` | `dfe_sources_from_catalogue` |
| `POST /sources/import` | `sources.import` | `dfe sources import` | `dfe_sources_import` |
| `POST /sources/reconcile-apps` | `sources.reconcile-apps` | `dfe sources reconcile-apps` | `dfe_sources_reconcile_apps` |
| `POST /sources/seed` | `sources.seed` | `dfe sources seed` | `dfe_sources_seed` |
| `POST /sources/{source}/build` | `sources.build` | `dfe sources build` | `dfe_sources_build` |
| `POST /sources/{source}/deploy` | `sources.deploy` | `dfe sources deploy` | `dfe_sources_deploy` |
| `POST /sources/{source}/plan` | `sources.plan` | `dfe sources plan` | `dfe_sources_plan` |
| `POST /sources/{source}/promote-field` | `sources.promote-field` | `dfe sources promote-field` | `dfe_sources_promote_field` |
| `POST /sources/{source}/sample` | `sources.sample` | `dfe sources sample` | `dfe_sources_sample` |
| `PUT /sources/{source}` | `sources.apply` | `dfe sources apply` | `dfe_sources_apply` |

</details>

## system

11 operations under system, where each goes and how many consumer files name its old path:

| Old | New | Status | Consumers |
| --- | --- | --- | --- |
| `GET /system/defaults` | `GET /system/defaults` | unchanged | ui 2 |
| `PATCH /system/defaults` | `PUT /system/defaults` | moved [1] | ui 2 |
| `GET /system/defaults/drift` | `GET /system/defaults/drift` | unchanged | ui 2 |
| `GET /system/organisation` | `GET /system/organisation` | unchanged | 0 |
| `PUT /system/organisation` | `PUT /system/organisation` | unchanged | 0 |
| `GET /system/retention` | `GET /system/retention` | unchanged | ui 2 |
| `PUT /system/retention` | `PUT /system/retention` | unchanged | ui 2 |
| `GET /system/schema` | `GET /system/schema` | unchanged | infra 98, docker 3 |
| `GET /system/settings` | `GET /system/settings` | unchanged | ui 2 |
| `GET /system/status` | `GET /system/status` | unchanged | 0 |
| `GET /system/version` | `GET /system/version` | unchanged | ui 3, infra 1 |

Notes:

1. PATCH folds into the apply, which takes the whole desired state.

The operation id, CLI command and MCP tool of each new path under system:

| New | Operation id | CLI | MCP tool |
| --- | --- | --- | --- |
| `GET /system/defaults/drift` | `system.defaults.drift` | `dfe system defaults drift` | `dfe_system_defaults_drift` |
| `GET /system/defaults` | `system.defaults.get` | `dfe system defaults get` | `dfe_system_defaults_get` |
| `GET /system/organisation` | `system.organisation.get` | `dfe system organisation get` | `dfe_system_organisation_get` |
| `GET /system/retention` | `system.retention.get` | `dfe system retention get` | `dfe_system_retention_get` |
| `GET /system/schema` | `system.schema` | `dfe system schema` | `dfe_system_schema` |
| `GET /system/settings` | `system.settings` | `dfe system settings` | `dfe_system_settings` |
| `GET /system/status` | `system.status` | `dfe system status` | `dfe_system_status` |
| `GET /system/version` | `system.version` | `dfe system version` | `dfe_system_version` |
| `PUT /system/defaults` | `system.defaults.apply` | `dfe system defaults apply` | `dfe_system_defaults_apply` |
| `PUT /system/organisation` | `system.organisation.apply` | `dfe system organisation apply` | `dfe_system_organisation_apply` |
| `PUT /system/retention` | `system.retention.apply` | `dfe system retention apply` | `dfe_system_retention_apply` |

## Frozen: protocol

Protocol surface: token issue, OIDC or SCIM (RFC 7644) fixes its format.

<details>
<summary>The 27 frozen operations under protocol</summary>

The 27 frozen operations. A frozen operation keeps its path and has no MCP tool:

| Operation | Operation id | CLI | Consumers |
| --- | --- | --- | --- |
| `POST /auth/login` | `auth.login` | `dfe auth login` | ui 6, infra 1, docker 1, cli 1 |
| `POST /auth/logout` | `auth.logout` | `dfe auth logout` | ui 3 |
| `GET /auth/me` | `auth.me.list` | `dfe auth me list` | ui 7, cli 1 |
| `POST /auth/oidc/link` | `auth.oidc.link` | `dfe auth oidc link` | 0 |
| `POST /auth/oidc/reauth` | `auth.oidc.reauth` | `dfe auth oidc reauth` | 0 |
| `GET /auth/oidc/{provider}/callback` | `auth.oidc.callback.list` | `dfe auth oidc callback list` | ui 2, infra 3 |
| `GET /auth/oidc/{provider}/login` | `auth.oidc.login.list` | `dfe auth oidc login list` | ui 3, infra 1 |
| `GET /auth/permissions` | `auth.permissions.list` | `dfe auth permissions list` | ui 2 |
| `POST /auth/reauth` | `auth.reauth` | `dfe auth reauth` | 0 |
| `POST /auth/refresh` | `auth.refresh` | `dfe auth refresh` | ui 5 |
| `GET /auth/setup-status` | `auth.setup-status.list` | `dfe auth setup-status list` | ui 4, infra 5, docker 3 |
| `POST /auth/setup/retire-admin` | `auth.setup.retire-admin` | `dfe auth setup retire-admin` | docker 1 |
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

## Frozen: sigma

Inert for 2.2.1 and hidden from the CLI and MCP. Placed when sigma returns.

<details>
<summary>The 30 frozen operations under sigma</summary>

The 30 frozen operations. A frozen operation keeps its path and has no MCP tool:

| Operation | Operation id | CLI | Consumers |
| --- | --- | --- | ---: |
| `GET /sigma/bindings` | `sigma.bindings.list` | - | 0 |
| `GET /sigma/bindings/{rule_id}` | `sigma.bindings.get` | - | 0 |
| `DELETE /sigma/bindings/{rule_id}` | `sigma.bindings.delete` | - | 0 |
| `GET /sigma/catalogue` | `sigma.catalogue.list` | - | 0 |
| `GET /sigma/catalogue/{rule_id}` | `sigma.catalogue.get` | - | 0 |
| `PUT /sigma/catalogue/{rule_id}` | `sigma.catalogue.apply` | - | 0 |
| `DELETE /sigma/catalogue/{rule_id}` | `sigma.catalogue.delete` | - | 0 |
| `POST /sigma/catalogue/{rule_id}/adopt` | `sigma.catalogue.adopt` | - | 0 |
| `POST /sigma/catalogue/{rule_id}/deselect` | `sigma.catalogue.deselect` | - | 0 |
| `POST /sigma/catalogue/{rule_id}/select` | `sigma.catalogue.select` | - | 0 |
| `GET /sigma/logsource` | `sigma.logsource.list` | - | 0 |
| `GET /sigma/mappings/{source_name}` | `sigma.mappings.get` | - | 0 |
| `POST /sigma/propagate` | `sigma.propagate` | - | 0 |
| `GET /sigma/propagations/{task_id}` | `sigma.propagations.get` | - | 0 |
| `GET /sigma/providers` | `sigma.providers.list` | - | 0 |
| `POST /sigma/providers` | `sigma.providers.create` | - | 0 |
| `GET /sigma/providers/{name}` | `sigma.providers.get` | - | 0 |
| `PUT /sigma/providers/{name}` | `sigma.providers.apply` | - | 0 |
| `DELETE /sigma/providers/{name}` | `sigma.providers.delete` | - | 0 |
| `POST /sigma/providers/{name}/disable` | `sigma.providers.disable` | - | 0 |
| `POST /sigma/providers/{name}/enable` | `sigma.providers.enable` | - | 0 |
| `POST /sigma/providers/{name}/sync` | `sigma.providers.sync` | - | 0 |
| `GET /sigma/selected` | `sigma.selected.list` | - | 0 |
| `GET /sigma/syncs/{task_id}` | `sigma.syncs.get` | - | 0 |
| `GET /sigma/views` | `sigma.views.list` | - | 0 |
| `POST /sigma/views` | `sigma.views.create` | - | 0 |
| `GET /sigma/views/{source_name}` | `sigma.views.get` | - | 0 |
| `POST /sigma/views/{source_name}` | `sigma.views.post` | - | 0 |
| `PUT /sigma/views/{source_name}` | `sigma.views.apply` | - | 0 |
| `DELETE /sigma/views/{source_name}` | `sigma.views.delete` | - | 0 |

</details>

## To decide

### apps-depth

An instance's children sit 4 levels deep under the `deployment` root: drop `deployment` from the apps path, or raise the depth limit to 4.

<details>
<summary>The 22 operations under apps-depth</summary>

The 22 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /apps/{service}/{instance}/config` | decide | ui 3 |
| `PUT /apps/{service}/{instance}/config` | decide | ui 3 |
| `DELETE /apps/{service}/{instance}/config` | decide | ui 3 |
| `GET /apps/{service}/{instance}/files/{set_name}` | decide | ui 3 |
| `POST /apps/{service}/{instance}/files/{set_name}/copy` | decide | ui 2 |
| `POST /apps/{service}/{instance}/files/{set_name}/dry-run` | decide | ui 2 |
| `POST /apps/{service}/{instance}/files/{set_name}/link` | decide | ui 2 |
| `GET /apps/{service}/{instance}/files/{set_name}/links` | decide | ui 2 |
| `POST /apps/{service}/{instance}/files/{set_name}/relink` | decide | ui 2 |
| `GET /apps/{service}/{instance}/files/{set_name}/{filename}` | decide | ui 3 |
| `PUT /apps/{service}/{instance}/files/{set_name}/{filename}` | decide | ui 3 |
| `DELETE /apps/{service}/{instance}/files/{set_name}/{filename}` | decide | ui 3 |
| `GET /apps/{service}/{instance}/history` | decide | ui 2 |
| `GET /apps/{service}/{instance}/metrics` | decide | ui 2 |
| `GET /apps/{service}/{instance}/metrics/series` | decide | ui 2 |
| `GET /apps/{service}/{instance}/metrics/totals` | decide | 0 |
| `GET /apps/{service}/{instance}/routing` | decide | ui 2 |
| `POST /apps/{service}/{instance}/routing/sync` | decide | ui 2 |
| `GET /apps/{service}/{instance}/scaling` | decide | ui 5 |
| `PUT /apps/{service}/{instance}/scaling` | decide | ui 5 |
| `GET /apps/{service}/{instance}/status` | decide | ui 2 |
| `GET /apps/{service}/{instance}/values` | decide | 0 |

</details>

### detection-rules

Detection rules (hunt SQL and CEL): `rules` is kept for routing rules under `sources` and `ingest`, so these need a place of their own.

<details>
<summary>The 20 operations under detection-rules</summary>

The 20 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /rules` | decide | ui 3, infra 1 |
| `POST /rules` | decide | ui 3, infra 1 |
| `GET /rules-v2` | decide | 0 |
| `POST /rules-v2` | decide | 0 |
| `POST /rules-v2/from-hyperdx` | decide | 0 |
| `POST /rules-v2/preview` | decide | 0 |
| `POST /rules-v2/run` | decide | 0 |
| `POST /rules-v2/validate` | decide | 0 |
| `GET /rules-v2/{name}` | decide | 0 |
| `PUT /rules-v2/{name}` | decide | 0 |
| `DELETE /rules-v2/{name}` | decide | 0 |
| `GET /rules-v2/{name}/executions` | decide | 0 |
| `POST /rules/from-hyperdx` | decide | 0 |
| `POST /rules/from-hyperdx/validate` | decide | 0 |
| `POST /rules/import` | decide | 0 |
| `POST /rules/preview` | decide | 0 |
| `POST /rules/validate` | decide | ui 2 |
| `GET /rules/{name}` | decide | ui 3 |
| `PUT /rules/{name}` | decide | ui 3 |
| `DELETE /rules/{name}` | decide | ui 3 |

</details>

### groups-scope

A group is system- or org-scoped, so `orgs/{org}/groups` cannot own a system group: one `identity/groups/{group}` collection with the scope as a field, or split between the two.

The 11 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /auth/groups` | decide | ui 2 |
| `POST /auth/groups` | decide | ui 2 |
| `GET /auth/groups/{name}` | decide | ui 2 |
| `PUT /auth/groups/{name}` | decide | ui 2 |
| `DELETE /auth/groups/{name}` | decide | ui 2 |
| `GET /auth/groups/{name}/attributes` | decide | 0 |
| `PUT /auth/groups/{name}/attributes` | decide | 0 |
| `POST /auth/groups/{name}/members` | decide | ui 2 |
| `DELETE /auth/groups/{name}/members/{username}` | decide | ui 2 |
| `GET /auth/groups/{name}/sensitive-attributes` | decide | 0 |
| `PUT /auth/groups/{name}/sensitive-attributes` | decide | 0 |

### compute-helpers

A compute-only helper that owns no resource: an action on the resource it serves, or a shared root for helpers.

The 8 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `POST /authoring/ai/create` | decide | 0 |
| `POST /authoring/ai/generate-vrl` | decide | 0 |
| `POST /authoring/ai/review` | decide | 0 |
| `POST /authoring/ai/suggest-schema` | decide | 0 |
| `POST /authoring/from-hyperdx` | decide | 0 |
| `POST /authoring/scaffold` | decide | 0 |
| `POST /cel/check` | decide | 0 |
| `POST /cel/check-batch` | decide | 0 |

### hunts-orgs

A hunt can target several customer orgs, so `orgs/{org}/hunts` cannot own every hunt.

The 8 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /hunts` | decide | ui 4, infra 1 |
| `POST /hunts` | decide | ui 4, infra 1 |
| `GET /hunts/status` | decide | ui 2 |
| `GET /hunts/{name}` | decide | ui 4 |
| `PUT /hunts/{name}` | decide | ui 4 |
| `DELETE /hunts/{name}` | decide | ui 4 |
| `GET /hunts/{name}/executions` | decide | 0 |
| `POST /hunts/{name}/run` | decide | ui 2 |

### synthetic-data

No root holds synthetic data.

The 7 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `POST /synthetic-data/generate` | decide | 0 |
| `POST /synthetic-data/lookalike` | decide | 0 |
| `GET /synthetic-data/packs` | decide | 0 |
| `POST /synthetic-data/stream` | decide | 0 |
| `GET /synthetic-data/streams` | decide | 0 |
| `GET /synthetic-data/streams/{operation}` | decide | 0 |
| `POST /synthetic-data/streams/{operation}/cancel` | decide | 0 |

### queries

No root holds queries: parameterised views, raw SQL and the cost leaderboard.

The 6 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `GET /queries/cost-leaderboard` | decide | 0 |
| `POST /queries/raw` | decide | 0 |
| `GET /queries/views` | decide | 0 |
| `GET /queries/views/namespaces` | decide | 0 |
| `GET /queries/views/{label}` | decide | 0 |
| `POST /queries/views/{label}/execute` | decide | 0 |

### repository

Console preferences and small objects scoped system, org or user: no root holds them.

The 6 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /repository/objects/{scope}/{scope_id}/{namespace}` | decide | ui 2 |
| `GET /repository/objects/{scope}/{scope_id}/{namespace}/{key}` | decide | ui 2 |
| `PUT /repository/objects/{scope}/{scope_id}/{namespace}/{key}` | decide | ui 2 |
| `DELETE /repository/objects/{scope}/{scope_id}/{namespace}/{key}` | decide | ui 2 |
| `GET /repository/preferences` | decide | ui 2 |
| `PATCH /repository/preferences` | decide | ui 2 |

### services-overlap

ServiceConfigRegistry overlaps the apps router's instance config: merge into `deployment/apps/{app}/instances/{instance}`, or retire.

The 6 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /services` | decide | infra 1 |
| `POST /services/seed` | decide | 0 |
| `GET /services/{service}/{instance}` | decide | 0 |
| `PUT /services/{service}/{instance}` | decide | 0 |
| `DELETE /services/{service}/{instance}` | decide | 0 |
| `POST /services/{service}/{instance}/validate` | decide | 0 |

### alert-destinations

Alert destinations are deployment-wide, optionally bound to a hunt: under `orgs/{org}` with alerts, or deployment-wide.

The 5 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /alerts/destinations` | decide | ui 2 |
| `POST /alerts/destinations` | decide | ui 2 |
| `GET /alerts/destinations/{name}` | decide | ui 2 |
| `PUT /alerts/destinations/{name}` | decide | ui 2 |
| `DELETE /alerts/destinations/{name}` | decide | ui 2 |

### derived-schemas

A derived schema's base is not in its path today, and nesting under `schemas/{schema}/derived` needs it there.

The 5 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `GET /schemas/definitions/derived` | decide | 0 |
| `GET /schemas/definitions/derived/{schema_path}` | decide | 0 |
| `POST /schemas/definitions/derived/{schema_path}` | decide | 0 |
| `PUT /schemas/definitions/derived/{schema_path}` | decide | 0 |
| `DELETE /schemas/definitions/derived/{schema_path}` | decide | 0 |

### fieldmap-defaults

Default field maps belong to no source: an `ingest/field-maps/{field_map}` collection, or another root.

The 4 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /field-maps` | decide | ui 2, infra 1 |
| `POST /field-maps` | decide | ui 2, infra 1 |
| `POST /field-maps/seed` | decide | ui 2 |
| `GET /field-maps/{standard}` | decide | ui 2 |

### helm-vars

Generic overlay-var CRUD: under `governance/settings`, under `deployment`, or retired once apps and backing services cover it.

The 4 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /helm/files` | decide | ui 2 |
| `GET /helm/files/{name}/vars` | decide | ui 2 |
| `PUT /helm/files/{name}/vars/{path}` | decide | ui 2 |
| `DELETE /helm/files/{name}/vars/{path}` | decide | ui 2 |

### overlays

Backing-service overlay files: under `deployment/backing-services/{service}`, which needs each overlay's service, or a collection of their own.

The 4 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /backing-services/overlays` | decide | 0 |
| `GET /backing-services/overlays/{name}/vars` | decide | 0 |
| `PUT /backing-services/overlays/{name}/vars/{path}` | decide | ui 2 |
| `DELETE /backing-services/overlays/{name}/vars/{path}` | decide | ui 2 |

### accounts-me

The caller's own account: an `identity/accounts/me` alias, or an `identity/me` singleton beside the frozen `auth/me`.

The 3 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /auth/accounts/me` | decide | ui 2 |
| `PUT /auth/accounts/me` | decide | ui 2 |
| `POST /auth/accounts/reset-password` | decide | ui 2 |

### clickhouse-cloud

ClickHouse Cloud status, start and stop: actions on `deployment/backing-services/{service}`, or a singleton of their own.

The 3 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /system/clickhouse-cloud` | decide | ui 2 |
| `POST /system/clickhouse-cloud/start` | decide | ui 2 |
| `POST /system/clickhouse-cloud/stop` | decide | ui 2 |

### gitops-classes

The resource-class enumeration generated clients build their selects from: no root holds it.

The 3 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `GET /gitops/classes` | decide | 0 |
| `GET /gitops/classes/{cls}/resources` | decide | 0 |
| `GET /gitops/classes/{cls}/resources/{name}/vars` | decide | 0 |

### samples

Sample tasks: fold into `system/operations/{operation}` with the result inline, or keep a collection of their own.

The 3 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `POST /sample` | decide | infra 1 |
| `GET /samples` | decide | infra 1 |
| `GET /samples/{task_id}` | decide | 0 |

### client-config

The console's runtime bootstrap: `system/client-config`, or where the console first reads it.

The 2 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /config/client` | decide | ui 2, infra 1 |
| `GET /config/features` | decide | 0 |

### hyperdx

The Search reads for the caller's org: under `orgs/{org}`, or a root of their own.

The 2 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /hyperdx/connection` | decide | 0 |
| `GET /hyperdx/sources` | decide | ui 1 |

### lifecycle

Lifecycle state covers apps and backing services: an action on each, or a collection of its own.

The 2 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /lifecycle` | decide | ui 2, infra 1 |
| `POST /lifecycle/{name}` | decide | ui 2 |

### pipeline-templates

Whether these Vector templates are what the `pipelines/{pipeline}` root holds.

The 2 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `POST /pipeline/build` | decide | 0 |
| `GET /pipeline/templates` | decide | 0 |

### source-schema-overlap

Overlaps the sources router's own route for the same source: merge into it, or keep both.

The 2 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `POST /schemas/{source_name}/build` | decide | 0 |
| `GET /schemas/{source_name}/columns` | decide | 0 |

### usage-scope

Usage reads the whole deployment or one org, and `orgs/{org}/usage` covers only the second.

The 2 operations this question holds:

| Operation | Status | Consumers |
| --- | --- | ---: |
| `GET /usage` | decide | 0 |
| `GET /usage/overview` | decide | 0 |

### defaults-apply

The action's name is the apply verb, which `PUT /system/defaults` takes.

The 1 operation this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `POST /system/defaults/apply` | decide | ui 2 |

### deployment-facts

What this deployment runs: the `deployment` singleton's own read, kept for the Big Dial, or a read beside it.

The 1 operation this question holds:

| Operation | Status | Consumers |
| --- | --- | --- |
| `GET /system/deployment` | decide | infra 2 |
