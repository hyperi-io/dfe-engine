# RBAC - identity resolution and sign-in

This page is section 2.1 of [rbac.md](rbac.md), kept under that number so section references resolve. First login and password changes (section 3.5) are in [rbac-first-login.md](rbac-first-login.md).

## 2.1 Identity Resolution Chain

Every request takes one credential to an account or a key, the account or key to its groups, and the groups to roles, before `authorize()` decides the action.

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
  accTitle: L4 Detail -- Identity resolution chain
  accDescr: OIDC headers, a password login and a bearer JWT each bind an account, and the account's groups resolve. An API key resolves the groups the key lists. The groups give the roles, grants and orgs, and the authorisation check allows or denies the action.

  hdr["<b>OIDC headers</b>"]
  login["<b>Password login</b>"]
  jwt["<b>Bearer JWT</b>"]
  key["<b>API key</b>"]
  acct["<b>Account groups</b>"]
  keyg["<b>Key groups</b>"]
  res["<b>Roles, grants and orgs</b>"]
  authz{"<b>Action allowed?</b>"}
  allow(["<b>Allowed</b>"])
  deny(["<b>Denied</b>"])
  hdr --> acct
  login --> acct
  jwt --> acct
  key --> keyg
  acct --> res
  keyg --> res
  res --> authz
  authz -->|yes| allow
  authz -.->|no| deny
  class authz decision
  class deny error
  class hdr,login,jwt,key,acct,keyg,res,allow part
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

*Figure 1. L4 Detail -- Identity resolution chain. The arrow to Denied is the refusal.* Up: [rbac.md](rbac.md).

| Credential | Identity | Groups |
|---|---|---|
| OIDC headers | `X-Oidc-Subject` | `X-Oidc-Groups` |
| Password login | `POST /auth/login` | The account's |
| Bearer JWT | The verified `sub` | The account's |
| API key | `X-API-Key`, or `Authorization` on the SCIM routes and [`/mcp`](../reference/mcp.md) | The key's `groups` field |

- OIDC headers are read when `auth.trust_proxy_auth_headers` is on and `X-Oidc-Groups` is recorded on the account the sign-in binds.
- A password login checks `AccountStore.verify_password()` and an API key checks `APIKeyStore.verify()`.
- A bearer JWT's verified `sub` binds an account.
- The account's groups for a bearer JWT are the group files listing it as a member, plus the groups an IdP asserts when an IdP owns it.

The roles step takes member groups by name and IdP identifiers by linked `source_id`, and unions their roles, scoped grants and `org_ids`. `authorize(auth, action)` then matches the action against the roles' permissions with `permission_matches()`, wildcards included ([section 2.5](rbac-roles.md#25-authorization-engine)).

## How an IdP group links

An identifier an IdP asserts, in a token's groups claim, `X-Oidc-Groups` or a SCIM record, takes a group when that group's `source_id` is the identifier. Its `source_provider` must be the provider the login came through (or one `auth.source_provider_bindings` joins to it). A group's name links nothing, so an IdP group that happens to be called `dfe-admins` gets no roles until an admin links it. Logins through `X-Oidc-Groups` count as the provider `auth.proxy_provider` gives (default `oidc`).

A link names its provider. A group with a `source_id` and no `source_provider` would answer every provider that asserts the id, so the group stores will not write one. A group file or document that has one loads unlinked: the id is dropped and links no provider, its members keep the group's roles, and the engine logs a warning naming the group and counts it on `auth_groups_unlinked_total{reason="no_provider"}`. The next write to that group saves it without the id, so link it again by setting both fields.

`auth.source_provider_bindings` joins each stamp straight to one OIDC provider, and settings turn down a chain such as `{"legacy": "scim", "scim": "entra"}`, where a target is itself a stamp. An IdP sign-in is admitted on the providers its account's stamp answers for, the set its roles resolve through, so a SCIM account stamped `scim` is admitted on `scim` and `entra` but not on another stamp bound to `entra`.

## Provisioning people over SCIM

Okta and Entra work with their default attribute mappings. To connect one:

1. Create an API key whose group has a role that can write accounts and groups. Keep it as you would an admin's password: whoever holds it can create, change and turn off accounts. A create or a group change needs the rights to grant the roles it brings. The connector's key isn't held to the [rule on groups that decide what ClickHouse reads](rbac-groups.md#account-and-group-writes). A person calling the SCIM routes is.
2. In the IdP's provisioning settings, set the base URL to `https://<engine host>/api/v1/scim/v2` and the token to the API key. The SCIM routes take the key in `Authorization`, with or without `Bearer`.
3. Bind the connector to the OIDC provider people sign in through: `auth.source_provider_bindings` of `{"scim": "<provider>"}`. This step is required. Only that provider's sign-ins join provisioned accounts, and with no binding none do: a first sign-in with a provisioned address gets `401 email_held`.
4. List the email domain in that provider's `trusted_email_domains`.
5. Give each pushed group a role. A group arrives with none, and a person who holds no role can't sign in. Its name can hold letters, digits, `.`, `_` and `-`.

A person's first sign-in joins the account with their verified email ([Linked sign-ins](#linked-sign-ins)) and holds the groups the connector put it in.

## What SCIM attributes store

- `userName` is kept as sent and is unique ignoring case. The account's name, which is its SCIM `id`, is the `userName` in lower case with everything but letters, digits and `-` turned into `-`. A short hash follows when that name is taken.
- `emails` gives the account its primary address, else the `work` one. An address that isn't valid, or is in a special-use domain such as `.local`, is left out and logged.
- `password` is kept on a create at 12 characters or more. A shorter one, such as the placeholder Okta sends, isn't stored, and the engine log and the audit event name the account. A `PUT` or `PATCH` never changes a password.

A `PUT` clears an `emails` or `externalId` it leaves out. A `PATCH` stores `active`, `userName`, `externalId` and `emails`, and answers `200` to any other attribute without storing it. Either one that turns a person off does so even where the engine can't use the rest of its body. SCIM can't change the `userName` or email of the local admin or break-glass account. It leaves the email of an account another provider owns as it is.

## Addresses and duplicate accounts

**After upgrading an engine that already had a connector,** restart provisioning at the IdP once, so it sends every address again. An account has no email from SCIM until then.

**Before giving an address to somebody else,** disable the old account and change its address (or delete the account), let the connector finish, then create the new person. If the new account was created first, provision that person again.

**A twin** is a provisioned account whose address another account already holds, as when somebody signed in before the connector was set up. The person keeps signing in to the account they have. The engine logs both names, and turning off the twin doesn't turn off the other account, so disable that one as well.

## First sign-in to a provisioned account

An IdP `sub` looks up the account with that exact name, then the one named by its folded form: lower case, with everything but letters, digits and `-` turned into `-`. A `sub` that finds neither joins an account by email or gets one of its own. If only the case of a stored name differs, it gets the plain `401` and the audit reason `name_case_differs`.

The first sign-in to an account a bound stamp provisioned must match it exactly, case and punctuation included:

- An `externalId` that equals the account name, or folds to it, is the one `sub` that matches. With `userName` `jdoe` and `externalId` `JDOE`, the `sub` `jdoe` is turned down.
- With any other `externalId`, or none, the SCIM `userName` is the match.
- An account the IdP created before the engine recorded subjects matches on `externalId` alone.

The account then records that `sub`, and later sign-ins compare against it. Anything else that finds the account gets the plain `401` and an `auth.jit.login_refused` audit event with the reason `subject_unconfirmed`.

To let the owner in, first check that the refused `sub` is theirs. Then set the account's `externalId` to it with a SCIM `PUT` that also sends `userName` and the account's current `active` value. A `PUT` without `userName` answers `400`, and one without `active` enables the account. Make the same change in the connector's attribute mapping, because its next sync can put the old value back before the owner signs in.

Deleting the account also lets the next sign-in create it, but it comes back without the groups it was added to by hand. If the connector creates the person again after that, a `userName` that is the sign-in account's name gets a `409`. Any other gets a `201` and makes a twin ([Addresses and duplicate accounts](#addresses-and-duplicate-accounts)), so delete the account and restart provisioning before the person signs in.

## Sign-ins through a gateway

A sign-in through `X-Oidc-Groups` resolves its roles the way a token does, from the account the sign-in binds: the groups its asserted identifiers link to, plus every group with the account in its member list. A gateway that forwards no groups claim, Envoy among them, reaches roles through that membership and no other way, so on those deployments adding an account to a group by hand is how its roles arrive.

## The sign-in allowlist

The linked groups are the sign-in allowlist as well. An IdP sign-in, through the OIDC callback or `X-Oidc-Groups`, is admitted when the account it binds to would hold a role, from a group its identifiers link to or a group with the account in its member list. A linked group with no role, which is every group the sync creates until an admin gives it one, admits nobody.

An OIDC callback sign-in also needs an email the IdP verified, in a domain the provider's `trusted_email_domains` lists, or it gets `401 email_untrusted` and writes nothing. A provider with no trusted domains admits nobody.

Anyone else gets `401 no_role_granted` (a sign-in the console started, with `return_to`, goes back to the console with that code in the URL fragment instead) and an `auth.jit.login_refused` audit event. A first sign-in leaves no account. An existing account records the groups its IdP asserts at that sign-in and has every session ended, as a logout ends them. An issued token then answers `401 session_ended` on any route, refresh included. The local admin links the first group. Break-glass can only make a local admin ([The recovery session](rbac-first-login.md#the-recovery-session)). Adding an account to a group by hand admits someone the IdP groups do not cover, which is the one way in through a `manual`-mode provider.

A sign-in whose account file is empty gets `401 account_emptied` until an administrator restores the file from a backup. An engine killed while it creates an account can leave an empty file that has no backup, so delete that one. The same `401` answers a first sign-in whose email is still in a file that doesn't load, or gave the damaged file its name (`jane@example.com` gives `jane-example-com.yaml`). While any other account file except those of `admin` and `breakglass` is empty or doesn't load, every first sign-in the engine would match by email gets `503 service_unavailable`, and the log names the files. People who have signed in before aren't held up.

## Group links and providers

An admin sets `source_id` and `source_provider` together through the groups API or dfe-ui's group form ([section 4.4](rbac-groups.md#44-group-sync-process)). `source_provider` names the provider with the logins the link answers. Where a `token_claim` provider's claim holds names (Okta's default, dex, Keycloak), `source_id` is the name the IdP sends. For Entra it is the object ID.

A groups claim sent as one string is split on commas, never on whitespace (`src/dfe_engine/auth/oidc/rp.py`), and `X-Oidc-Groups` is split on commas. So a string claim of `SOC Analysts` is the one group `SOC Analysts`. A `source_id` containing a comma matches an array claim on the relying-party path and nothing else.

A provider carries an `org` when it belongs to one and that org's own admins manage it. The rules are in [Org administrators](rbac-roles.md#221-org-administrators).

## Linked sign-ins

One account can take several sign-ins: its own password or IdP, plus IdP sign-ins linked to it. A linked sign-in's session is the account's, so disabling, blocking or logging out the account covers all of them. Each sign-in's IdP groups are recorded on its own entry, and the account holds the groups every entry links to.

A sign-in links on its first login through the OIDC callback when all of these hold:

- The IdP vouches for the email: `email_verified` is true, or `xms_edov` from Entra, which sends no `email_verified` (see [idp-setup/entra.md](idp-setup/entra.md)). An address read from `preferred_username` or `upn` never counts.
- The provider's `trusted_email_domains` lists the email's domain.
- Exactly one account holds the email, ignoring case, among accounts whose email is vouched for: an admin set it, a trusted IdP verified it, a SCIM connector sent it, or it is a local account's email from before linking existed. An email a user set on their own account through `PUT /api/v1/auth/accounts/me` never counts, so nobody can claim another person's address. The local admin, break-glass and soft-deleted accounts never count. With two holders the sign-in is refused, after an `auth.identity.link_skipped` audit event.
- The account has no sign-in from the same provider under another `sub`, its own or a linked one. A second `sub` gets a plain `401` and an `auth.jit.login_refused` audit event with the reason `second_subject`. It isn't given an account of its own.

An account an IdP owns links at once. A local account links only after its password: the callback answers `409 link_required` with `account` and a `link_ticket` (the console's hand-back carries them in the URL fragment), and `POST /api/v1/auth/oidc/link` with the ticket and the password links and signs in. The ticket lasts 10 minutes and authenticates nothing else. Wrong passwords count against the account's sign-in throttle. Either way the sign-in must leave the account holding a role, and a disabled or blocked account refuses it.

A sign-in through `X-Oidc-*` headers never links, because the headers carry no proof, but it follows a link made through the callback.

## When a person's `sub` changes

A provider sends a new `sub` for the same person when the directory recreates them, and Entra does it for everyone when the app registration is replaced.

For one person, check that both sign-ins are theirs. Then:

- If the old sign-in is in the account's `identities`, unlink it with `DELETE /api/v1/auth/accounts/{username}/identities/{key}`. The next sign-in links.
- If the old `sub` is the account's own, delete the account. The next sign-in creates it, without the groups it was added to by hand.

## Replacing a provider's app registration

Use these steps only when the provider will send a new `sub` for everyone, as Entra does for a new app registration. A new client secret on the same registration changes no `sub` and needs none of this.

Add the new registration as a new provider with a new name. Each person links back to their own account by email at their next sign-in and keeps the groups they were added to by hand. Do the steps in order:

1. **Clear old addresses first.** Disable the account of anyone who has left. If their address now belongs to somebody else, delete the account instead. **For anyone still here whose address has changed, save their current address on the account.** Whoever holds an address links to the account that has it, and a disabled account turns the address's new owner away.
2. **Sign in as a local admin.** Break-glass can only make one first. An admin who signs in through the old provider loses that role part-way through and can't finish.
3. **Fix unverified emails.** In `GET /api/v1/auth/accounts`, find each account with `email_verified` not true where `oidc_id` or an entry in `identities` names the old provider. Check the address and save it with different capitals: a changed address counts as verified, and matching ignores case. If the email is blank, enter the person's address, because a blank one can't be saved. Skip this and those people are turned away or get a second account.
4. **Create the new provider** with the same `trusted_email_domains`. Register its own callback address at the IdP, because the address holds the provider name.
5. **Repoint `auth.source_provider_bindings`.** Change every entry that names the old provider to the new one and restart the engine. Don't bind the old name to the new one: that makes them one provider, and everyone's new `sub` is turned down.
6. **Have one admin sign in through the new provider.** Check that they land on their own account with their admin role. Stop here if they don't.
7. **Point each linked group's `source_provider` at the new name.** From then on people hold those groups once they've signed in through the new provider. A local account is asked for its password once more, to link the new sign-in.
8. **Set `enabled` to false on the old provider. Don't delete it:** deleting a provider soft-deletes every account it owns.

## Link records and shared emails

A first callback sign-in that does not link while another account holds its email is refused with `email_held` and writes nothing, so one email is one account. An email that account's owner set themselves never blocks, so nobody can lock a colleague out of their identity provider. Trusting the provider's domain lets the sign-in link instead.

Trust a domain only on a provider whose directory you control. An IdP that lets its users set their own email would let them claim another person's account.

Each linked sign-in also has a small link record under the account store's `links/` directory, named after the sign-in, which points at its account so a returning sign-in finds it in one read. An account's `identities` lists its linked sign-ins. `DELETE /api/v1/auth/accounts/{username}/identities/{key}` unlinks one, ends every session of the account and leaves the sign-in an account of its own. Deleting the account deletes its links, and deleting a provider unlinks every sign-in through it. Creating or editing an account refuses an email another linkable account holds (`409 email_taken`). Other accounts that share an email are left as they are.

## Sign-in while the deploy repo can't be read

- **The local admin** gets `503 service_unavailable` with a `Retry-After` until the deploy repo is cloned and a version of `governance/settings/auth.yaml` loads, because only the repo says whether the account is retired. A first install creates the account once the repo is cloned, or at the next start after the file is fixed.
- **`breakglass`** can sign in with its password while the engine can't read `governance/settings/auth.yaml`, whatever `enabled` says there. That covers a repo that isn't cloned yet and a file with no version that loads. Where an earlier version loads, its `enabled` holds. An engine started on an empty auth directory has no `breakglass` account until the repo is cloned.
- **Every other local account** signs in as usual.

## Local accounts and role changes

A new account can't take the local admin's name or `breakglass`, whatever the letter case. If the store already has the admin's name in another letter case, the engine starts without a local admin and the log names the account to delete. The next start creates the admin. A seed account in the config with such a name stops the start, and so does one naming `breakglass`.

A local account signs in with its username, or with its email when exactly one local account holds that email vouched for, as linking counts it. A provisioned account with a password signs in with its `userName` as well. A stored account name always comes first. Failed sign-ins by email or `userName` count against the account name's throttle.

For a local account the group files are the authority. The API routes keep the account's `groups` list in step, but that list grants nothing. A member removed from a group file in the live store loses that group's roles and orgs at its next engine request. That holds whether the API removed it, someone edited the file in the engine's auth directory, or dfe-infra's `authConfig.groupsConfigMap` value seeded a changed file in at pod start.

The engine's auth never reads the deploy repo's `governance/rbac/groups` or `governance/rbac/roles`, so an edit there changes nothing. An account an IdP owns (JIT or SCIM) holds the groups its record says the IdP asserts as well, so a group an operator adds it to by hand sits beside those.

dfe-hyperdx decides on the `role` claim of the token it holds, so there a role taken away lasts until that token expires or is refreshed (`api.jwt_expire_minutes`).
