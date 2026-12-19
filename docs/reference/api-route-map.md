# API route map

Where each engine API operation goes in the resource hierarchy. `scripts/route_map.py` generates this page from the engine's routes, `scripts/route-plan.toml` and `scripts/route-consumers.json`: change those and run `uv run python scripts/generate_openapi.py`, never this page.

One row per operation the engine serves today, except an undecided one: those share a row per path, with their methods listed. **New path** is where it goes, and its operation id, `dfe` CLI command and MCP tool all come from that path. An MCP tool exists only for an operation that opts in. **Consumers** counts the files in each repo that name the old path, whatever the method (ui = dfe-ui 8c5e6a4a5bbe, infra = dfe-infra a235b788df2a, docker = dfe-docker 4ba5d7ab78f7, cli = dfe-engine 80f738fbc544). Every path is below `/api/v1`. A method written `POST -> PUT` changes on the move.

## Summary

The 341 operations, by what happens to each:

| Status | Operations | Meaning |
| --- | ---: | --- |
| moved | 88 | A new path, method or both |
| merged into | 10 | Folded into the operation **New path** names |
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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/app-contracts/{service}` | GET | `/deployment/apps/{app}/contract` | moved [1] | 0 |
| `/apps` | GET | `/deployment/apps` | moved | ui 4, infra 2 |
| `/apps/{service}/{instance}` | GET | `/deployment/apps/{app}/instances/{instance}` | moved | ui 2 |
| `/backing-services` | GET | `/deployment/backing-services` | moved | ui 2, infra 1 |
| `/backing-services/{service}` | GET | `/deployment/backing-services/{service}` | moved | 0 |
| `/deployment/admin-links` | GET | `/deployment/admin-links` | unchanged | ui 3, infra 1 |
| `/kafka/topics` | GET | `/deployment/topics` | moved | infra 1 |
| `/apps/{service}/instances` | POST -> PUT | `/deployment/apps/{app}/instances/{instance}` | moved [2] | ui 3 |
| `/kafka/topics/ensure` | POST | `/deployment/topics/ensure` | moved | 0 |
| `/kafka/topics/remove` | POST | `/deployment/topics/remove` | moved | 0 |
| `/kafka/topics/update` | POST | `/deployment/topics/update` | moved | 0 |
| `/apps/{service}/{instance}` | DELETE | `/deployment/apps/{app}/instances/{instance}` | moved | ui 2 |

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/gitops/auto-merge` | GET | `/governance/settings/{setting}` | moved [1] | ui 3 |
| `/gitops/log` | GET | `/governance/changes` | moved [2] | ui 2 |
| `/governance/actions` | GET | `/governance/actions` | unchanged | ui 2 |
| `/governance/actions/{name}` | GET | `/governance/actions/{action}` | moved [3] | ui 2 |
| `/governance/policies` | GET | `/governance/policies` | unchanged | ui 2 |
| `/governance/policies/{name}` | GET | `/governance/policies/{policy}` | moved [3] | ui 2 |
| `/library` | GET | `/governance/library` | moved | ui 3, infra 1 |
| `/library/kinds` | GET | `/governance/library/kinds` | moved | ui 2 |
| `/library/{artifact}` | GET | `/governance/library/{item}` | moved | ui 2 |
| `/library/{artifact}/usage` | GET | `/governance/library/{item}/usage` | moved | ui 2 |
| `/library/{artifact}/versions` | GET | `/governance/library/{item}/versions` | moved | ui 2 |
| `/library/{artifact}/versions/{version}` | GET | `/governance/library/{item}/versions/{version}` | moved | ui 2 |
| `/governance/actions/{name}/invoke` | POST | `/governance/actions/{action}/invoke` | moved [3] | ui 3 |
| `/governance/admin/actions` | POST -> PUT | `/governance/actions/{action}` | moved [4] | ui 3 |
| `/governance/admin/actions/validate` | POST -> PUT | `/governance/actions/{action}` | merged into [5] | 0 |
| `/governance/admin/policies` | POST -> PUT | `/governance/policies/{policy}` | moved [4] | ui 2 |
| `/governance/ch-rbac/reconcile` | POST | `/governance/ch-rbac/reconcile` | unchanged | ui 2 |
| `/library` | POST -> PUT | `/governance/library/{item}` | moved [4] | ui 3, infra 1 |
| `/library/{artifact}/rollback` | POST | `/governance/library/{item}/rollback` | moved | ui 2 |
| `/library/{artifact}/versions` | POST | `/governance/library/{item}/versions` | moved | ui 2 |
| `/gitops/auto-merge` | PUT | `/governance/settings/{setting}` | moved [1] | ui 3 |
| `/library/{artifact}/state` | PUT | `/governance/library/{item}/state` | moved | ui 2 |
| `/library/{artifact}/tags/{tag}` | PUT | `/governance/library/{item}/tags/{tag}` | moved | ui 2 |
| `/library/{artifact}` | PATCH -> PUT | `/governance/library/{item}` | merged into [6] | ui 2 |
| `/governance/admin/actions/{name}` | DELETE | `/governance/actions/{action}` | moved | ui 3 |
| `/governance/admin/policies/{name}` | DELETE | `/governance/policies/{policy}` | moved | ui 2 |
| `/library/{artifact}` | DELETE | `/governance/library/{item}` | moved | ui 2 |
| `/library/{artifact}/tags/{tag}` | DELETE | `/governance/library/{item}/tags/{tag}` | moved | ui 2 |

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/auth/accounts` | GET | `/identity/accounts` | moved | ui 2, cli 1 |
| `/auth/accounts/availability` | GET -> PUT | `/identity/accounts/{account}` | merged into [1] | 0 |
| `/auth/accounts/{username}` | GET | `/identity/accounts/{account}` | moved | ui 2 |
| `/auth/accounts/{username}/attributes` | GET | `/identity/accounts/{account}/attributes` | moved | 0 |
| `/auth/accounts/{username}/git-status` | GET | `/identity/accounts/{account}/git-status` | moved | 0 |
| `/auth/accounts/{username}/sensitive-attributes` | GET | `/identity/accounts/{account}/sensitive-attributes` | moved | 0 |
| `/auth/api-keys` | GET | `/identity/api-keys` | moved | ui 2 |
| `/auth/oidc-providers` | GET | `/identity/oidc-providers` | moved | ui 2 |
| `/auth/oidc-providers/{name}` | GET | `/identity/oidc-providers/{provider}` | moved | ui 2 |
| `/auth/oidc-providers/{name}/test` | GET | `/identity/oidc-providers/{provider}/test` | moved | ui 2 |
| `/auth/oidc-providers/{name}/verify-login` | GET | `/identity/oidc-providers/{provider}/verify-login` | moved | ui 2 |
| `/auth/roles` | GET | `/identity/roles` | moved | ui 2 |
| `/auth/roles/scopes` | GET | `/identity/roles/scopes` | moved | ui 2 |
| `/auth/roles/{name}` | GET | `/identity/roles/{role}` | moved | ui 2 |
| `/auth/accounts` | POST -> PUT | `/identity/accounts/{account}` | merged into [2] | ui 2, cli 1 |
| `/auth/accounts/{username}/reset-password` | POST | `/identity/accounts/{account}/reset-password` | moved | ui 2 |
| `/auth/accounts/{username}/rotate-password` | POST | `/identity/accounts/{account}/rotate-password` | moved | 0 |
| `/auth/api-keys` | POST | `/identity/api-keys` | moved | ui 2 |
| `/auth/oidc-providers` | POST -> PUT | `/identity/oidc-providers/{provider}` | merged into [2] | ui 2 |
| `/auth/oidc-providers/{name}/sync` | POST | `/identity/oidc-providers/{provider}/sync` | moved | ui 2 |
| `/auth/roles` | POST -> PUT | `/identity/roles/{role}` | merged into [2] | ui 2 |
| `/auth/accounts/{username}` | PUT | `/identity/accounts/{account}` | moved | ui 2 |
| `/auth/accounts/{username}/attributes` | PUT | `/identity/accounts/{account}/attributes` | moved | 0 |
| `/auth/accounts/{username}/sensitive-attributes` | PUT | `/identity/accounts/{account}/sensitive-attributes` | moved | 0 |
| `/auth/oidc-providers/{name}` | PUT | `/identity/oidc-providers/{provider}` | moved | ui 2 |
| `/auth/roles/{name}` | PUT | `/identity/roles/{role}` | moved | ui 2 |
| `/auth/accounts/{username}` | DELETE | `/identity/accounts/{account}` | moved | ui 2 |
| `/auth/accounts/{username}/identities/{key}` | DELETE | `/identity/accounts/{account}/identities/{identity}` | moved | 0 |
| `/auth/api-keys/{short_token}` | DELETE | `/identity/api-keys/{key}` | moved | ui 2 |
| `/auth/oidc-providers/{name}` | DELETE | `/identity/oidc-providers/{provider}` | moved | ui 2 |
| `/auth/roles/{name}` | DELETE | `/identity/roles/{role}` | moved | ui 2 |

Notes:

1. Validation is the apply with `dry_run=true`.
2. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | ---: |
| `/ingest/compat` | GET | `/ingest/compat` | unchanged | 0 |
| `/ingest/compat-profiles` | GET | `/ingest/compat-profiles` | unchanged | 0 |
| `/ingest/compat-profiles/{profile}` | GET | `/ingest/compat-profiles/{profile}` | unchanged | 0 |
| `/ingest/rules` | GET | `/ingest/rules` | unchanged | 0 |
| `/ingest/rules/order` | POST | `/ingest/rules/order` | unchanged | 0 |
| `/ingest/compat` | PUT | `/ingest/compat` | unchanged | 0 |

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | ---: |
| `/operations` | GET | `/operations` | unchanged [1] | 0 |
| `/operations/{operation}` | GET | `/operations/{operation}` | unchanged [1] | 0 |
| `/operations/{operation}/cancel` | POST | `/operations/{operation}/cancel` | unchanged [1] | 0 |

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/orgs` | GET | `/orgs` | unchanged | ui 5, infra 1, cli 1 |
| `/orgs/available-ids` | GET | `/orgs/available-ids` | unchanged | 0 |
| `/orgs/{name}` | GET | `/orgs/{org}` | moved [1] | ui 3 |
| `/orgs/{org}/ingest-credentials` | GET | `/orgs/{org}/ingest-credentials` | unchanged | 0 |
| `/orgs/{org}/ingest-credentials/{credential}` | GET | `/orgs/{org}/ingest-credentials/{credential}` | unchanged | 0 |
| `/orgs` | POST -> PUT | `/orgs/{org}` | merged into [2] | ui 5, infra 1, cli 1 |
| `/orgs/{org}/ingest-credentials/{credential}/rotate` | POST | `/orgs/{org}/ingest-credentials/{credential}/rotate` | unchanged | 0 |
| `/orgs/{name}` | PUT | `/orgs/{org}` | moved [1] | ui 3 |
| `/orgs/{org}/ingest-credentials/{credential}` | PUT | `/orgs/{org}/ingest-credentials/{credential}` | unchanged | 0 |
| `/orgs/{name}` | DELETE | `/orgs/{org}` | moved [1] | ui 3 |
| `/orgs/{org}/ingest-credentials/{credential}` | DELETE | `/orgs/{org}/ingest-credentials/{credential}` | unchanged | 0 |

Notes:

1. Same URL: the path parameter is renamed.
2. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/schemas` | GET | `/schemas` | unchanged | ui 2, infra 1 |
| `/schemas/definitions/{schema_path}/export` | GET | `/schemas/{schema}/export` | moved | 0 |
| `/schemas/definitions/{schema_path}/versions/columns` | GET | `/schemas/{schema}/versions/columns` | moved | ui 3 |
| `/schemas/vocabulary` | GET | `/schemas/vocabulary` | unchanged | 0 |
| `/schemas/definitions/{schema_path}` | POST -> PUT | `/schemas/{schema}` | moved [1] | ui 5 |
| `/schemas/definitions/{schema_path}/versions` | POST | `/schemas/{schema}/versions` | moved | ui 2 |
| `/schemas/elastic-converter` | POST | `/schemas/elastic-converter` | unchanged | ui 2 |
| `/schemas/definitions/{schema_path}` | DELETE | `/schemas/{schema}` | moved | ui 5 |
| `/schemas/import` | POST | `/schemas/import` | unchanged | 0 |
| `/schemas/definitions/{schema_path}` | PATCH -> PUT | `/schemas/{schema}` | merged into [2] | ui 5 |
| `/schemas/definitions/{schema_path}/versions/{version}` | DELETE | `/schemas/{schema}/versions/{version}` | moved | ui 2 |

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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/field-maps/{standard}/{source}` | GET | `/sources/{source}/field-maps/{field_map}` | moved | ui 2 |
| `/schemas/{source_name}/json-paths` | GET | `/sources/{source}/json-paths` | moved | ui 3 |
| `/schemas/{source_name}/sample-rows` | GET | `/sources/{source}/sample-rows` | moved | ui 2 |
| `/sources` | GET | `/sources` | unchanged | ui 5, infra 4, docker 1 |
| `/sources/catalogue` | GET | `/sources/catalogue` | unchanged | ui 2 |
| `/sources/catalogue-tags` | GET | `/sources/catalogue-tags` | unchanged | 0 |
| `/sources/engines` | GET | `/sources/engines` | unchanged | ui 2 |
| `/sources/{name}` | GET | `/sources/{source}` | moved [1] | ui 8, infra 2, docker 1 |
| `/sources/{name}/columns` | GET | `/sources/{source}/columns` | moved [1] | ui 2 |
| `/sources/{name}/export` | GET | `/sources/{source}/export` | moved [1] | 0 |
| `/sources/{name}/flow` | GET | `/sources/{source}/flow` | moved [1] | ui 2 |
| `/sources/{name}/lag` | GET | `/sources/{source}/lag` | moved [1] | 0 |
| `/sources/{name}/signals` | GET | `/sources/{source}/signals` | moved [1] | 0 |
| `/sources/{name}/versions/{version}` | GET | `/sources/{source}/versions/{version}` | moved [1] | ui 2 |
| `/schemas/{source_name}/promote-field` | POST | `/sources/{source}/promote-field` | moved | ui 3 |
| `/sources` | POST -> PUT | `/sources/{source}` | merged into [2] | ui 5, infra 4, docker 1 |
| `/sources/bulk` | POST | `/sources/bulk` | unchanged | ui 2 |
| `/sources/from-catalogue` | POST | `/sources/from-catalogue` | unchanged | ui 2 |
| `/sources/import` | POST | `/sources/import` | unchanged | 0 |
| `/sources/reconcile-apps` | POST | `/sources/reconcile-apps` | unchanged | 0 |
| `/sources/seed` | POST | `/sources/seed` | unchanged | ui 2 |
| `/sources/{name}/build` | POST | `/sources/{source}/build` | moved [1] | ui 2 |
| `/sources/{name}/deploy` | POST | `/sources/{source}/deploy` | moved [1] | ui 4, infra 1 |
| `/sources/{name}/plan` | POST | `/sources/{source}/plan` | moved [1] | ui 2 |
| `/sources/{name}` | PATCH -> PUT | `/sources/{source}` | merged into [3] | ui 8, infra 2, docker 1 |
| `/sources/{source}/sample` | POST | `/sources/{source}/sample` | unchanged | 0 |
| `/sources/{name}` | PUT | `/sources/{source}` | moved [1] | ui 8, infra 2, docker 1 |
| `/field-maps/{standard}/{source}` | DELETE | `/sources/{source}/field-maps/{field_map}` | moved | ui 2 |
| `/sources/{name}` | DELETE | `/sources/{source}` | moved [1] | ui 8, infra 2, docker 1 |

Notes:

1. Same URL: the path parameter is renamed.
2. One PUT creates (`If-None-Match: *`) and replaces (`If-Match`).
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

| Old path | Method | New path | Status | Consumers |
| --- | --- | --- | --- | --- |
| `/system/defaults` | GET | `/system/defaults` | unchanged | ui 2 |
| `/system/defaults/drift` | GET | `/system/defaults/drift` | unchanged | ui 2 |
| `/system/organisation` | GET | `/system/organisation` | unchanged | 0 |
| `/system/retention` | GET | `/system/retention` | unchanged | ui 2 |
| `/system/schema` | GET | `/system/schema` | unchanged | infra 98, docker 3 |
| `/system/settings` | GET | `/system/settings` | unchanged | ui 2 |
| `/system/status` | GET | `/system/status` | unchanged | 0 |
| `/system/version` | GET | `/system/version` | unchanged | ui 3, infra 1 |
| `/system/organisation` | PUT | `/system/organisation` | unchanged | 0 |
| `/system/retention` | PUT | `/system/retention` | unchanged | ui 2 |
| `/system/defaults` | PATCH -> PUT | `/system/defaults` | moved [1] | ui 2 |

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

| Path | Method | Operation id | CLI | Consumers |
| --- | --- | --- | --- | --- |
| `/auth/me` | GET | `auth.me.list` | `dfe auth me list` | ui 7, cli 1 |
| `/auth/oidc/{provider}/callback` | GET | `auth.oidc.callback.list` | `dfe auth oidc callback list` | ui 2, infra 3 |
| `/auth/oidc/{provider}/login` | GET | `auth.oidc.login.list` | `dfe auth oidc login list` | ui 3, infra 1 |
| `/auth/permissions` | GET | `auth.permissions.list` | `dfe auth permissions list` | ui 2 |
| `/auth/setup-status` | GET | `auth.setup-status.list` | `dfe auth setup-status list` | ui 4, infra 5, docker 3 |
| `/scim/v2/Groups` | GET | `scim.v2.groups.list` | `dfe scim v2 groups list` | 0 |
| `/scim/v2/Groups/{group_id}` | GET | `scim.v2.groups.get` | `dfe scim v2 groups get` | 0 |
| `/scim/v2/ResourceTypes` | GET | `scim.v2.resource-types.list` | `dfe scim v2 resource-types list` | 0 |
| `/scim/v2/Schemas` | GET | `scim.v2.schemas.list` | `dfe scim v2 schemas list` | 0 |
| `/scim/v2/ServiceProviderConfig` | GET | `scim.v2.service-provider-config.list` | `dfe scim v2 service-provider-config list` | 0 |
| `/scim/v2/Users` | GET | `scim.v2.users.list` | `dfe scim v2 users list` | infra 1 |
| `/scim/v2/Users/{user_id}` | GET | `scim.v2.users.get` | `dfe scim v2 users get` | 0 |
| `/auth/login` | POST | `auth.login` | `dfe auth login` | ui 6, infra 1, docker 1, cli 1 |
| `/auth/logout` | POST | `auth.logout` | `dfe auth logout` | ui 3 |
| `/auth/oidc/link` | POST | `auth.oidc.link` | `dfe auth oidc link` | 0 |
| `/auth/oidc/reauth` | POST | `auth.oidc.reauth` | `dfe auth oidc reauth` | 0 |
| `/auth/reauth` | POST | `auth.reauth` | `dfe auth reauth` | 0 |
| `/auth/refresh` | POST | `auth.refresh` | `dfe auth refresh` | ui 5 |
| `/auth/setup/retire-admin` | POST | `auth.setup.retire-admin` | `dfe auth setup retire-admin` | docker 1 |
| `/scim/v2/Groups` | POST | `scim.v2.groups.create` | `dfe scim v2 groups create` | 0 |
| `/scim/v2/Users` | POST | `scim.v2.users.create` | `dfe scim v2 users create` | infra 1 |
| `/scim/v2/Groups/{group_id}` | PUT | `scim.v2.groups.apply` | `dfe scim v2 groups apply` | 0 |
| `/scim/v2/Users/{user_id}` | PUT | `scim.v2.users.apply` | `dfe scim v2 users apply` | 0 |
| `/scim/v2/Groups/{group_id}` | PATCH | `scim.v2.groups.update` | `dfe scim v2 groups update` | 0 |
| `/scim/v2/Users/{user_id}` | PATCH | `scim.v2.users.update` | `dfe scim v2 users update` | 0 |
| `/scim/v2/Groups/{group_id}` | DELETE | `scim.v2.groups.delete` | `dfe scim v2 groups delete` | 0 |
| `/scim/v2/Users/{user_id}` | DELETE | `scim.v2.users.delete` | `dfe scim v2 users delete` | 0 |

</details>

## Frozen: sigma

Inert for 2.2.1 and hidden from the CLI and MCP. Placed when sigma returns.

<details>
<summary>The 30 frozen operations under sigma</summary>

The 30 frozen operations. A frozen operation keeps its path and has no MCP tool:

| Path | Method | Operation id | CLI | Consumers |
| --- | --- | --- | --- | ---: |
| `/sigma/bindings` | GET | `sigma.bindings.list` | - | 0 |
| `/sigma/bindings/{rule_id}` | GET | `sigma.bindings.get` | - | 0 |
| `/sigma/catalogue` | GET | `sigma.catalogue.list` | - | 0 |
| `/sigma/catalogue/{rule_id}` | GET | `sigma.catalogue.get` | - | 0 |
| `/sigma/logsource` | GET | `sigma.logsource.list` | - | 0 |
| `/sigma/mappings/{source_name}` | GET | `sigma.mappings.get` | - | 0 |
| `/sigma/propagations/{task_id}` | GET | `sigma.propagations.get` | - | 0 |
| `/sigma/providers` | GET | `sigma.providers.list` | - | 0 |
| `/sigma/providers/{name}` | GET | `sigma.providers.get` | - | 0 |
| `/sigma/selected` | GET | `sigma.selected.list` | - | 0 |
| `/sigma/syncs/{task_id}` | GET | `sigma.syncs.get` | - | 0 |
| `/sigma/views` | GET | `sigma.views.list` | - | 0 |
| `/sigma/views/{source_name}` | GET | `sigma.views.get` | - | 0 |
| `/sigma/catalogue/{rule_id}/adopt` | POST | `sigma.catalogue.adopt` | - | 0 |
| `/sigma/catalogue/{rule_id}/deselect` | POST | `sigma.catalogue.deselect` | - | 0 |
| `/sigma/catalogue/{rule_id}/select` | POST | `sigma.catalogue.select` | - | 0 |
| `/sigma/propagate` | POST | `sigma.propagate` | - | 0 |
| `/sigma/providers` | POST | `sigma.providers.create` | - | 0 |
| `/sigma/providers/{name}/disable` | POST | `sigma.providers.disable` | - | 0 |
| `/sigma/providers/{name}/enable` | POST | `sigma.providers.enable` | - | 0 |
| `/sigma/providers/{name}/sync` | POST | `sigma.providers.sync` | - | 0 |
| `/sigma/views` | POST | `sigma.views.create` | - | 0 |
| `/sigma/views/{source_name}` | POST | `sigma.views.post` | - | 0 |
| `/sigma/catalogue/{rule_id}` | PUT | `sigma.catalogue.apply` | - | 0 |
| `/sigma/providers/{name}` | PUT | `sigma.providers.apply` | - | 0 |
| `/sigma/views/{source_name}` | PUT | `sigma.views.apply` | - | 0 |
| `/sigma/bindings/{rule_id}` | DELETE | `sigma.bindings.delete` | - | 0 |
| `/sigma/catalogue/{rule_id}` | DELETE | `sigma.catalogue.delete` | - | 0 |
| `/sigma/providers/{name}` | DELETE | `sigma.providers.delete` | - | 0 |
| `/sigma/views/{source_name}` | DELETE | `sigma.views.delete` | - | 0 |

</details>

## To decide

### apps-depth

An instance's children sit 4 levels deep under the `deployment` root: drop `deployment` from the apps path, or raise the depth limit to 4.

<details>
<summary>The 22 operations under apps-depth</summary>

The 22 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/apps/{service}/{instance}/config` | GET, PUT, DELETE | decide | ui 3 |
| `/apps/{service}/{instance}/files/{set_name}` | GET | decide | ui 3 |
| `/apps/{service}/{instance}/files/{set_name}/links` | GET | decide | ui 2 |
| `/apps/{service}/{instance}/files/{set_name}/{filename}` | GET, PUT, DELETE | decide | ui 3 |
| `/apps/{service}/{instance}/history` | GET | decide | ui 2 |
| `/apps/{service}/{instance}/metrics` | GET | decide | ui 2 |
| `/apps/{service}/{instance}/metrics/series` | GET | decide | ui 2 |
| `/apps/{service}/{instance}/metrics/totals` | GET | decide | 0 |
| `/apps/{service}/{instance}/routing` | GET | decide | ui 2 |
| `/apps/{service}/{instance}/scaling` | GET, PUT | decide | ui 5 |
| `/apps/{service}/{instance}/status` | GET | decide | ui 2 |
| `/apps/{service}/{instance}/values` | GET | decide | 0 |
| `/apps/{service}/{instance}/files/{set_name}/copy` | POST | decide | ui 2 |
| `/apps/{service}/{instance}/files/{set_name}/dry-run` | POST | decide | ui 2 |
| `/apps/{service}/{instance}/files/{set_name}/link` | POST | decide | ui 2 |
| `/apps/{service}/{instance}/files/{set_name}/relink` | POST | decide | ui 2 |
| `/apps/{service}/{instance}/routing/sync` | POST | decide | ui 2 |

</details>

### detection-rules

Detection rules (hunt SQL and CEL): `rules` is kept for routing rules under `sources` and `ingest`, so these need a place of their own.

The 20 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/rules` | GET, POST | decide | ui 3, infra 1 |
| `/rules-v2` | GET, POST | decide | 0 |
| `/rules-v2/{name}` | GET, PUT, DELETE | decide | 0 |
| `/rules-v2/{name}/executions` | GET | decide | 0 |
| `/rules/{name}` | GET, PUT, DELETE | decide | ui 3 |
| `/rules-v2/from-hyperdx` | POST | decide | 0 |
| `/rules-v2/preview` | POST | decide | 0 |
| `/rules-v2/run` | POST | decide | 0 |
| `/rules-v2/validate` | POST | decide | 0 |
| `/rules/from-hyperdx` | POST | decide | 0 |
| `/rules/from-hyperdx/validate` | POST | decide | 0 |
| `/rules/import` | POST | decide | 0 |
| `/rules/preview` | POST | decide | 0 |
| `/rules/validate` | POST | decide | ui 2 |

### groups-scope

A group is system- or org-scoped, so `orgs/{org}/groups` cannot own a system group: one `identity/groups/{group}` collection with the scope as a field, or split between the two.

The 11 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/auth/groups` | GET, POST | decide | ui 2 |
| `/auth/groups/{name}` | GET, PUT, DELETE | decide | ui 2 |
| `/auth/groups/{name}/attributes` | GET, PUT | decide | 0 |
| `/auth/groups/{name}/sensitive-attributes` | GET, PUT | decide | 0 |
| `/auth/groups/{name}/members` | POST | decide | ui 2 |
| `/auth/groups/{name}/members/{username}` | DELETE | decide | ui 2 |

### compute-helpers

A compute-only helper that owns no resource: an action on the resource it serves, or a shared root for helpers.

The 8 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/authoring/ai/create` | POST | decide | 0 |
| `/authoring/ai/generate-vrl` | POST | decide | 0 |
| `/authoring/ai/review` | POST | decide | 0 |
| `/authoring/ai/suggest-schema` | POST | decide | 0 |
| `/authoring/from-hyperdx` | POST | decide | 0 |
| `/authoring/scaffold` | POST | decide | 0 |
| `/cel/check` | POST | decide | 0 |
| `/cel/check-batch` | POST | decide | 0 |

### hunts-orgs

A hunt can target several customer orgs, so `orgs/{org}/hunts` cannot own every hunt.

The 8 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/hunts` | GET, POST | decide | ui 4, infra 1 |
| `/hunts/status` | GET | decide | ui 2 |
| `/hunts/{name}` | GET, PUT, DELETE | decide | ui 4 |
| `/hunts/{name}/executions` | GET | decide | 0 |
| `/hunts/{name}/run` | POST | decide | ui 2 |

### synthetic-data

No root holds synthetic data.

The 7 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/synthetic-data/packs` | GET | decide | 0 |
| `/synthetic-data/streams` | GET | decide | 0 |
| `/synthetic-data/streams/{operation}` | GET | decide | 0 |
| `/synthetic-data/generate` | POST | decide | 0 |
| `/synthetic-data/lookalike` | POST | decide | 0 |
| `/synthetic-data/stream` | POST | decide | 0 |
| `/synthetic-data/streams/{operation}/cancel` | POST | decide | 0 |

### queries

No root holds queries: parameterised views, raw SQL and the cost leaderboard.

The 6 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/queries/cost-leaderboard` | GET | decide | 0 |
| `/queries/views` | GET | decide | 0 |
| `/queries/views/namespaces` | GET | decide | 0 |
| `/queries/views/{label}` | GET | decide | 0 |
| `/queries/raw` | POST | decide | 0 |
| `/queries/views/{label}/execute` | POST | decide | 0 |

### repository

Console preferences and small objects scoped system, org or user: no root holds them.

The 6 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/repository/objects/{scope}/{scope_id}/{namespace}` | GET | decide | ui 2 |
| `/repository/objects/{scope}/{scope_id}/{namespace}/{key}` | GET, PUT, DELETE | decide | ui 2 |
| `/repository/preferences` | GET, PATCH | decide | ui 2 |

### services-overlap

ServiceConfigRegistry overlaps the apps router's instance config: merge into `deployment/apps/{app}/instances/{instance}`, or retire.

The 6 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/services` | GET | decide | infra 1 |
| `/services/{service}/{instance}` | GET, PUT, DELETE | decide | 0 |
| `/services/seed` | POST | decide | 0 |
| `/services/{service}/{instance}/validate` | POST | decide | 0 |

### alert-destinations

Alert destinations are deployment-wide, optionally bound to a hunt: under `orgs/{org}` with alerts, or deployment-wide.

The 5 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/alerts/destinations/{name}` | GET, PUT, DELETE | decide | ui 2 |
| `/alerts/destinations` | GET, POST | decide | ui 2 |

### derived-schemas

A derived schema's base is not in its path today, and nesting under `schemas/{schema}/derived` needs it there.

The 5 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/schemas/definitions/derived/{schema_path}` | GET, POST, PUT, DELETE | decide | 0 |
| `/schemas/definitions/derived` | GET | decide | 0 |

### fieldmap-defaults

Default field maps belong to no source: an `ingest/field-maps/{field_map}` collection, or another root.

The 4 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/field-maps` | GET, POST | decide | ui 2, infra 1 |
| `/field-maps/{standard}` | GET | decide | ui 2 |
| `/field-maps/seed` | POST | decide | ui 2 |

### helm-vars

Generic overlay-var CRUD: under `governance/settings`, under `deployment`, or retired once apps and backing services cover it.

The 4 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/helm/files` | GET | decide | ui 2 |
| `/helm/files/{name}/vars/{path}` | PUT, DELETE | decide | ui 2 |
| `/helm/files/{name}/vars` | GET | decide | ui 2 |

### overlays

Backing-service overlay files: under `deployment/backing-services/{service}`, which needs each overlay's service, or a collection of their own.

The 4 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/backing-services/overlays` | GET | decide | 0 |
| `/backing-services/overlays/{name}/vars/{path}` | PUT, DELETE | decide | ui 2 |
| `/backing-services/overlays/{name}/vars` | GET | decide | 0 |

### accounts-me

The caller's own account: an `identity/accounts/me` alias, or an `identity/me` singleton beside the frozen `auth/me`.

The 3 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/auth/accounts/me` | GET, PUT | decide | ui 2 |
| `/auth/accounts/reset-password` | POST | decide | ui 2 |

### clickhouse-cloud

ClickHouse Cloud status, start and stop: actions on `deployment/backing-services/{service}`, or a singleton of their own.

The 3 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/system/clickhouse-cloud` | GET | decide | ui 2 |
| `/system/clickhouse-cloud/start` | POST | decide | ui 2 |
| `/system/clickhouse-cloud/stop` | POST | decide | ui 2 |

### gitops-classes

The resource-class enumeration generated clients build their selects from: no root holds it.

The 3 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/gitops/classes` | GET | decide | 0 |
| `/gitops/classes/{cls}/resources` | GET | decide | 0 |
| `/gitops/classes/{cls}/resources/{name}/vars` | GET | decide | 0 |

### samples

Sample tasks: fold into `system/operations/{operation}` with the result inline, or keep a collection of their own.

The 3 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/samples` | GET | decide | infra 1 |
| `/samples/{task_id}` | GET | decide | 0 |
| `/sample` | POST | decide | infra 1 |

### client-config

The console's runtime bootstrap: `system/client-config`, or where the console first reads it.

The 2 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/config/client` | GET | decide | ui 2, infra 1 |
| `/config/features` | GET | decide | 0 |

### hyperdx

The Search reads for the caller's org: under `orgs/{org}`, or a root of their own.

The 2 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/hyperdx/connection` | GET | decide | 0 |
| `/hyperdx/sources` | GET | decide | ui 1 |

### lifecycle

Lifecycle state covers apps and backing services: an action on each, or a collection of its own.

The 2 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/lifecycle` | GET | decide | ui 2, infra 1 |
| `/lifecycle/{name}` | POST | decide | ui 2 |

### pipeline-templates

Whether these Vector templates are what the `pipelines/{pipeline}` root holds.

The 2 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/pipeline/templates` | GET | decide | 0 |
| `/pipeline/build` | POST | decide | 0 |

### source-schema-overlap

Overlaps the sources router's own route for the same source: merge into it, or keep both.

The 2 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/schemas/{source_name}/columns` | GET | decide | 0 |
| `/schemas/{source_name}/build` | POST | decide | 0 |

### usage-scope

Usage reads the whole deployment or one org, and `orgs/{org}/usage` covers only the second.

The 2 operations this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | ---: |
| `/usage` | GET | decide | 0 |
| `/usage/overview` | GET | decide | 0 |

### defaults-apply

The action's name is the apply verb, which `PUT /system/defaults` takes.

The 1 operation this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/system/defaults/apply` | POST | decide | ui 2 |

### deployment-facts

What this deployment runs: the `deployment` singleton's own read, kept for the Big Dial, or a read beside it.

The 1 operation this question holds, by path:

| Path | Methods | Status | Consumers |
| --- | --- | --- | --- |
| `/system/deployment` | GET | decide | infra 2 |
