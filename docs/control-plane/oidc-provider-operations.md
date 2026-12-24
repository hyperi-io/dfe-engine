# OIDC provider management and infrastructure

The admin API and CLI that manage OIDC providers and what a deployment provides for them. The auth model, the provider registry and the group adapters are in [oidc-rbac-architecture.md](oidc-rbac-architecture.md).

## The management API and CLI

Admin CRUD is at `/api/v1/auth/oidc-providers` (`src/dfe_engine/api/v1/oidc_providers.py`): create, list, get, update, delete (which lists orphaned groups), `{name}/sync`, `{name}/test` and `{name}/verify-login`. They need `oidc:read`, `oidc:write` and `oidc:delete`, at system scope or at the scope of the provider's org. `{name}/sync` needs `oidc:write` at system scope. An org's own admins manage its providers ([Org administrators](rbac-roles.md#221-org-administrators)). Every mutation emits an audit event and list is paginated. The `dfe` CLI is generated from `openapi.json`, so UI and CLI share one CRUD surface.

Create and update take the credential VALUES (`client_secret`, the Okta API token, the Entra client secret, the Google service account JSON), write them to the secret store and record the path, then re-register the provider with the relying party. A provider configured through the API alone completes a login with no env edit and no restart.

A `*_env` field takes an environment variable NAME, and a credential pasted there is a 422 naming the field. Detach deletes the provider's stored secrets.

Two checks help an onboard or offboard:

- `GET /{name}/verify-login` reports whether the client_id and client_secret
  resolve (the value is never returned) and whether the issuer's discovery
  document is reachable and well-formed. `{name}/test` checks the group-directory
  credentials, and does nothing for a generic provider.
- No single endpoint returns raw claims, groups, resolved roles and
  `org_ids` for a login. Assemble them from the callback JSON
  (`{subject,email,groups}`) and `GET /auth/me` (roles and `org_ids`).

## Infrastructure requirements

A deployment provides these, dfe-infra owns them and the engine consumes them:

- OIDC client credentials per provider, as env vars from a K8s Secret
  (materialised by ESO from OpenBao or a cloud secrets manager), or sent to the API. The provider config gives the env var NAMES, and the chart mounts the values. The tofu modules define the per-provider secret keys (client-id, client-secret, and extras such as the Google service account JSON, the Entra tenant-id and the Okta api-token).
- Cloud IAM provisioning in tofu: `tf-oidc-google` (the OAuth client is
  console-only, so the module creates the group-resolver service account), `tf-oidc-entra` (app
  registration requesting `User.Read.All` and `GroupMember.Read.All`, which an admin consents to) and `tf-oidc-okta` (OIDC
  app, groups claim and API token), under dfe-infra `terraform/modules/`. The engine reads the resulting credentials.
- DNS and TLS for the callback host. The relying-party callback is
  `https://{dfe_host}/api/v1/auth/oidc/{provider}/callback` (plus localhost for dev).
- Network egress to the IdP directory APIs for api-mode group resolution:
  `cloudidentity.googleapis.com`, the Admin SDK at `www.googleapis.com` when a
  service account is set, `graph.microsoft.com` and `{org}.okta.com`.
- The edge header path, a fallback. dfe-infra's gateway can verify an
  IdP token and inject `X-Oidc-Subject` (`jwtAuthn`, off by default), and the
  engine trusts it with `auth.trust_proxy_auth_headers` on and not otherwise. Envoy Gateway cannot
  map an array claim to a header, so `X-Oidc-Groups` never arrives and such a login
  holds no roles (dfe-infra `helm/edge/gateway/values.yaml`). The
  relying party is the login path. When the header path is used, Envoy must be
  the one way to reach the engine (NetworkPolicy), or the headers can be forged.
