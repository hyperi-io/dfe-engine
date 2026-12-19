# Identity provider setup

One page per identity provider, written for the customer's IdP admin. The DFE operator sends the admin the page for their IdP plus two values: the DFE console host and the provider name. The admin follows the page once and sends back the client credentials, the issuer and the group identifiers.

| IdP | Page | DFE provider type | Group link key |
|---|---|---|---|
| Google Workspace | [google.md](google.md) | `google` | The Cloud Identity group id, the part after `groups/` |
| Microsoft Entra ID | [entra.md](entra.md) | `entra_id` | The group's object id (a GUID) |
| Okta | [okta.md](okta.md) | `okta` | The group name the `groups` claim sends |

Every page uses the same redirect URI, built from those two values:

```text
https://<your DFE console host>/api/v1/auth/oidc/<provider-name>/callback
```

The operator creates the provider with `POST /api/v1/auth/oidc-providers` and links each DFE group by setting two fields in its group file: `source_provider`, the provider name, and `source_id`, the identifier from the table. A group file with a `source_id` and no `source_provider` loads unlinked, with a warning naming it in the engine log: no sign-in reaches it through that id. The provider model is in [section 4](../rbac-oidc-providers.md#4-oidc-provider-integration). The linking rules are in [How an IdP group links](../rbac-sign-in.md#how-an-idp-group-links).
