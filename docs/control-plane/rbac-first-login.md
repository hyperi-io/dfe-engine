# RBAC - first login and password changes

This page is section 3.5 of [rbac.md](rbac.md), kept under that number so section references resolve. The identity chain and the sign-in rules are in [rbac-sign-in.md](rbac-sign-in.md).

## 3.5 First Login: the two seeded accounts

The deploy mints the credentials, the engine turns down defaults, and the UI never holds a password. The seeded accounts are `admin` and `breakglass` and the second has its own section below.

`admin` takes its password from `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD`, filled by the deployment's secret store and issued with a forced change at first login. Every boot reasserts it until the admin replaces it, and after that on a rotation alone.

Set `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD_MANAGED=true` when the operator chose that password and every rebuild must sign in with it. The admin then has no forced change. Every boot puts the configured password back whenever the stored one differs, as for a seed account so a change made in the console lasts until the next restart.

Leave it off for a password a tool minted into a shared file or Secret (dfe-docker `make init`, the chart). The trade-off: anyone who can write the variable can issue themselves the admin at the next boot, as they can with an unmanaged one before its first login or by rotating it. Turning it off again issues the configured password with a forced change. The default-password refusal and admin retirement apply either way.

## The break-glass account

`breakglass` is the recovery account, verified against a bcrypt hash committed at `governance/settings/auth.yaml` in the deploy repo, so it survives losing the engine, the UI and the secret store:

```yaml
breakglass:
  password_hash: $2b$12$...   # minted once, never the plaintext
  enabled: true               # false locks the account out
```

`DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD` mints that hash on the first boot with none committed and is ignored afterwards. Clearing the hash on main brings that password back at the next start, so only `enabled: false` turns the account off. Gitops off means no hash and no break-glass account. Every attempt is audit-logged (`auth.breakglass.login`). With `enabled: false` the login answers `403 breakglass_disabled`, giving the setting and the file that turn the account back on, and a session already open makes no admin.

`enabled` and `admin_retired` take `true`, `yes`, `on` or `1`, and `false`, `no`, `off` or `0`. With any other value there, `breakglass` is off or `admin` is retired and the log names the setting. A blank `admin_retired` counts as left out. The engine ignores a key it doesn't know and names it in the log.

When `governance/settings/auth.yaml` doesn't load, the engine takes these settings and the retirement of `admin` from the last version before it that does. A merge can leave several such versions, and the strictest setting wins: off or retired if one says so, and a hash only if they all have it. When no version loads, the engine still starts, names the file in its log and holds `admin`'s sign-in until the file is fixed. A `breakglass` password change answers `503 service_unavailable` until the file is fixed. So do recovery-token sign-in, token sessions and the token routes, because an earlier version could bring a spent token back. A `governance/settings/recovery_token_use.yaml` that doesn't load or can't be written back stops them the same way.

On the deploy repo's forge, turn on merge commits or squash merges and turn off every other merge method. Require a reviewer from people for every change to `governance/settings/auth.yaml`. Exempt the engine's git identity: it must be able to push `auth.yaml` and `recovery_token_use.yaml` to main, production with `DFE_ENGINE_GITOPS_MODE=team` included, and a rejected push answers `503`.

## The recovery session

Signing in as `breakglass` opens a recovery session, never an admin one. The login answers `recovery_session: true` and no roles, and the token carries a `recovery_session` claim and no roles, groups or orgs. The session reaches two routes:

- `POST /api/v1/auth/recovery/admin` with `username` and `password`. A new name is created in `dfe-admins`. An existing local account holding a system-scope admin group takes the password and is enabled and unblocked. `breakglass`, `admin`, an IdP's account and any other account answer `409` (`protected_account`, `external_account`, `not_a_local_admin`).
- `POST /api/v1/auth/logout`.

Every other authenticated route answers `403 recovery_session`, and an ordinary session on the recovery route answers `403 recovery_session_required`. The gate is in `get_current_user` (`api/recovery_session.py`), which every authenticated route depends on, and it keys on the account rather than the token, so a break-glass token minted before it holds no more. A recovery session therefore can't change its own password or the recovery tokens.

The route checks everything, binds the session to the username, makes the admin and then ends every session of the credential, so each admin is one sign-in and one `auth.recovery.admin` audit event (warning). The `auth.recovery.session_end` event that follows has `end_published`, which says whether the deploy repo holds that end. A leaked password buys that event, not standing access.

A rejected request writes nothing, so the session still works. That covers a name that differs from an account or a recovery account only in letter case (`conflict`, `protected_account`), one ending in `-deleted` (422), an account file that doesn't load (`conflict`), an account of a disabled organisation (`org_disabled`) or of another organisation (`not_a_local_admin`) and a `dfe-admins` group that doesn't load with the `admin` role (503).

A write that fails part way can be sent again for the bound name, and another name answers `409 session_bound`. If the session can't be ended after the admin is made, it can set that admin's password again until it expires, and each time is audited.

## Where the session is bound

A recovery-token session is bound in `recovery_token_use.yaml`, in a commit that must land, so a replica that can't push makes no admin.

A break-glass session is bound in the replica's account store and works while the deploy repo is unreachable. Unless the replicas share that store it works on the replica that opened it alone, so send the sign-in, the recovery request and the new admin's first sign-in to one replica. Two replicas may each accept the same operator's break-glass sign-in: it can only create or reset a local admin, and holding the password is already full recovery rights.

The admin is kept in the account store under `DFE_ENGINE_AUTH_DIR`, on the engine's config volume, and not in the deploy repo. Sign in with it, then set up SSO or an admin you back up.

## Recovery tokens

Recovery tokens are the alternative to handing an operator the break-glass password. `POST /api/v1/auth/recovery/tokens` with `count` (1 to 20, default 10) issues a set, and the setup wizard's last step calls it. The response is the only time the tokens can be read. The deploy repo keeps their SHA-384 hashes beside the break-glass hash, so a set survives losing the engine and its account store:

```yaml
recovery_tokens:
  issued_at: "2026-12-19T02:00:00+00:00"
  issued_by: alice
  tokens:
    3f9a1c2e:            # the token's id, the dfe_rt_<id>_ part of it
      hash: sha384:...   # never the token
```

What each token has been used for is in `governance/settings/recovery_token_use.yaml`:

```yaml
3f9a1c2e:
  used_at: "2026-12-20T08:15:00+00:00"
  session: ""            # the session it has open, cleared when that ends
  admin: ops             # the one admin that session may make
  admin_at: "2026-12-20T08:16:00+00:00"
  ended_at: "2026-12-20T08:16:01+00:00"
```

Signing in or out writes that file alone, so neither can put a waiting set's review into conflict. An entry that can't be read counts as spent, and no token id is used twice.

`POST /api/v1/auth/recovery/login` with `token` opens the same recovery session break-glass opens, answering `remaining`, the other tokens left. The token is spent when that session binds an admin to it. Until then it signs in again and the newer session stops the older, so a `503` costs no token. The sign-in and the binding are commits conditional on the revision read, so one token makes one admin across every replica. When the answer to a push is lost, the engine asks the forge whether it holds the commit and goes ahead if it does. While the repo can't be used, sign-in answers `503` without its address. A malformed, unknown, wrong, spent or revoked token answers `401 invalid_recovery_token`, counted against the caller's address by the sign-in throttle. Every attempt logs `auth.recovery_token.login` (warning) with the token's id, throttled and failed ones too. A token over 128 characters answers 422 and isn't logged. With gitops off, or with a remote and `gitops.push` off, there are no tokens: issuing answers `409 recovery_tokens_unavailable`.

## Issuing and replacing a set

Issuing a new set revokes the old one, unspent tokens and open sessions alike. Signing out doesn't spend a token, so replace one you no longer trust by issuing a new set. The admin who issues it is signed in and can issue again if the printout is lost. A token makes an admin, so issuing needs the `admin` role itself (`account:write` alone answers 403) and a re-auth grant for the setting `recovery-tokens` (`POST /api/v1/auth/reauth`, else `403 reauth_required`). An API key can't issue a set. `GET /api/v1/auth/recovery/tokens` (`account:read`) reports `issued_at`, `issued_by`, `issued` and `remaining`, the tokens that have made no admin. A recovery session can do neither, so a leaked token can't replace the set.

The set is routed as a break-glass hash change is: on main at once in dev, solo and auto-merge, a review in production with `DFE_ENGINE_GITOPS_MODE=team`. The response says which: `live: true` when the tokens work now, `live: false` with `git.pending` naming the review, and the old set working until it merges. While it waits, `GET /api/v1/auth/recovery/tokens` names it in `pending`. A forge that won't open the pull request fails the issue with `503`, and the engine deletes the branch. If the delete fails too, the answer names the branch to delete. When a push goes unanswered and the forge can't confirm it, the `503` says it isn't known whether the set was issued and names a review branch that may be left. Look at `issued_at` and `pending` before issuing again. Every write of tokens, the break-glass hash and switch, or retirement is a commit conditional on the revision it read, retried up to three times on a moved head (`GitCrud.retry_on_conflict`), so no writer puts an older file back over another's. A write that loses every attempt answers `503 deploy_repo_busy`.

`breakglass.enabled: false` turns off the break-glass password, not the tokens. To revoke every token, issue a new set and discard it.

## Startup checks and setup-status

The engine will not start on an unset or default admin password unless `DFE_ENGINE_ENV` is a dev environment, the predicate gitops auto-merge gates on (`settings.is_dev_posture`), and the error gives the variable and the fix. A dev environment running the default reports `default_credentials: true` on setup-status, login and refresh, for the UI to banner and force a change. Each reads the admin account at the request, so the forced change clears it with no restart.

A retired admin needs no password, and only the deploy repo says it's retired. So an engine that can't clone the repo starts without this check, unless its account store has an enabled admin, and makes it once the repo is cloned. Until the password is set, every request that needs the repo answers 503 and the log gives the variable.

Other repos copy the predicate `auth.bootstrap.default_credentials_in_use`: strip surrounding whitespace, then treat empty and `changeme` as the default. An exact comparison reads the `"changeme\n"` a Secret or `.env` line delivers as a minted password.

setup-status reports `deploy_kind` (`docker`, `kubernetes` or `local`, from `DFE_ENGINE_DEPLOYMENT_TARGET`, else scalo's runtime detection) and `credential_fetch_command`, the way to read the minted password:

- `make creds` for a docker checkout.
- `kubectl -n <ns> get secret <name> -o jsonpath='{.data.<key>}' | base64 -d` for kubernetes.
- The environment file for local.

A docker install published as one compose file has no checkout and so no `make`. Its deployer names the command in `DFE_ENGINE_DEPLOYMENT_CREDENTIAL_COMMAND` and that wins. Both survive setup completion, because that is when an operator has lost the password.

## Changing passwords

`POST /auth/accounts/{username}/reset-password` changes either password on every deployment, and is the console's one password action for each. The changed password works at the next sign-in, and the engine keeps it where that account's password lives so a restart does not undo it:

- `admin`: the live account store and its whole account doc at `governance/rbac/accounts/<admin>.yaml`. With gitops off, the live account store alone.
- `breakglass`: its bcrypt hash at `governance/settings/auth.yaml`, which every boot seeds the account from. With gitops off there is no `breakglass` account.

A deployment that commits straight to main (dev, solo, auto-merge) is done at once. Production with `DFE_ENGINE_GITOPS_MODE=team` opens a review instead, and the response's `git.pending` holds the PR URL, or the merge command when no forge is configured. `GET /auth/accounts/{username}/git-status` reports when it has merged.

The new password holds across a restart while the review is open, which is until it merges or its branch is deleted. From then on main's hash applies at the next start, whether merged, edited by hand or put back by a `git revert`. A revert also overrides a review opened before it. So does merging a branch that changed the hash and put it back, or setting a file merged with conflict markers to the hash that merge brought in. Merging another review but keeping main's hash isn't a revert. An engine started on an empty auth directory takes main's copy.

An engine that can't read the deploy repo or the account's file on main at its start keeps the live password and logs a warning with the account. It checks again every `DFE_ENGINE_GITOPS_CONVERGE_INTERVAL_SECONDS` (60 by default) until it can. A file that doesn't load on a review branch or in an older commit is logged and skipped.

## Rotating and retiring admin

`POST /auth/accounts/{admin}/rotate-password` changes the value the deployment injects, not the live password. It writes the deployment's secret store when `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD_SECRET_PATH` is set. Otherwise it answers 501 with the command that changes it where the deployment keeps it (`store_command`):

- `kubectl patch secret` on kubernetes.
- An edit of `env/engine.env` then `make up` for a docker checkout.
- The deployer's own `DFE_ENGINE_DEPLOYMENT_ROTATION_COMMAND`.

The next boot issues the rotated value with a forced change. The engine never writes the password into its YAML store. The rotated password faces the two rules that gate startup, 12 characters minimum and never the default, so a rotation cannot lock the deployment out of its next boot. Either is a 422 naming the field. Any other account answers 400 `not_store_backed` and is reset instead.

The console never retires `admin`: its first login replaces the minted password, and from then on it is reset like any other account. `POST /api/v1/auth/setup/retire-admin` remains for an operator with a policy to disable it once the deployment has another admin. Retiring disables `admin`, which moves its session marker, so every token already issued to it is refused from the next request.

## The last admin

Setup's `first_user` step completes only once an enabled, unblocked account other than `admin` and `breakglass` holds a system-scope group carrying the `admin` role.

A write that leaves no usable system admin is refused with `409 last_admin` (SCIM answers `409`). That covers disabling, blocking, deleting or demoting an account, unlinking its sign-in, and a group write that drops members, removes `admin` from its roles, moves its link or deletes it. Usable means enabled, unblocked and past any issued password. `breakglass` never counts, so a working recovery credential can't stand in for the last normal admin. `admin` counts while it can sign in.
