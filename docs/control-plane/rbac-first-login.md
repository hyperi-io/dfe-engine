# RBAC - first login and password changes

This page is section 3.5 of [rbac.md](rbac.md), kept under that number so section references resolve. The identity chain and the sign-in rules are in [rbac-sign-in.md](rbac-sign-in.md).

## 3.5 First Login: the two seeded accounts

The deploy mints the credentials, the engine turns down defaults, and the UI never holds a password. The seeded accounts are `admin` and `breakglass` and the second has its own section below.

`admin` takes its password from `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD`, filled by the deployment's secret store and issued with a forced change at first login. Every boot reasserts it until the admin replaces it, and after that on a rotation alone.

Set `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD_MANAGED=true` when the operator chose that password and every rebuild must sign in with it. The admin then has no forced change. Every boot puts the configured password back whenever the stored one differs, as for a seed account so a change made in the console lasts until the next restart.

Leave it off for a password a tool minted into a shared file or Secret (dfe-docker `make init`, the chart). The trade-off: anyone who can write the variable can issue themselves the admin at the next boot, as they can with an unmanaged one before its first login or by rotating it. Turning it off again issues the configured password with a forced change. The default-password refusal and admin retirement apply either way.

## The break-glass account

`breakglass` is the recovery admin, verified against a bcrypt hash committed at `governance/settings/auth.yaml` in the deploy repo, so it survives losing the engine, the UI and the secret store:

```yaml
breakglass:
  password_hash: $2b$12$...   # minted once, never the plaintext
  enabled: true               # false locks the account out
```

`DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD` mints that hash on the first boot with none committed and is ignored afterwards. Clearing the hash on main brings that password back at the next start, so only `enabled: false` turns the account off. Gitops off means no hash and no break-glass account. Every attempt is audit-logged (`auth.breakglass.login`). With `enabled: false` the login answers `403 breakglass_disabled`, giving the setting and the file that turn the account back on.

`enabled` and `admin_retired` take `true`, `yes`, `on` or `1`, and `false`, `no`, `off` or `0`. With any other value there, `breakglass` is off or `admin` is retired and the log names the setting. A blank `admin_retired` counts as left out. The engine ignores a key it doesn't know and names it in the log.

When `governance/settings/auth.yaml` doesn't load, the engine takes these settings and the retirement of `admin` from the last version before it that does. A merge can leave several such versions, and the strictest setting wins: off or retired if one says so, and a hash only if they all have it. When no version loads, the engine stops at its start and names the file. A `breakglass` password change answers `503 service_unavailable` until the file is fixed.

On the deploy repo's forge, turn on merge commits or squash merges and turn off every other merge method. Require a reviewer for every change to `governance/settings/auth.yaml`.

## Startup checks and setup-status

The engine will not start on an unset or default admin password unless `DFE_ENGINE_ENV` is a dev environment, the predicate gitops auto-merge gates on (`settings.is_dev_posture`), and the error gives the variable and the fix. A dev environment running the default reports `default_credentials: true` on setup-status, login and refresh, for the UI to banner and force a change. Each reads the admin account at the request, so the forced change clears it with no restart.

A retired admin needs no password, and only the deploy repo says it's retired. So an engine that can't clone the repo starts without this check, unless its account store has an enabled admin, and makes it once the repo is cloned. Until the password is set, every request that needs the repo answers 503 and the log gives the variable.

Other repos copy the predicate `auth.bootstrap.default_credentials_in_use`: strip surrounding whitespace, then treat empty and `changeme` as the default. An exact comparison reads the `"changeme\n"` a Secret or `.env` line delivers as a minted password.

setup-status reports `deploy_kind` (`docker`, `kubernetes` or `local`, from `DFE_ENGINE_DEPLOYMENT_TARGET`, else scalo's runtime detection) and `credential_fetch_command`, the way to read the minted password:

- `make creds` for a docker checkout.
- `kubectl -n <ns> get secret <name> -o jsonpath='{.data.<key>}' | base64 -d` for kubernetes.
- The environment file for local.

A docker install published as one compose file has no checkout and so no `make`. Its deployer names the command in `DFE_ENGINE_DEPLOYMENT_CREDENTIAL_COMMAND` and that wins. Both survive setup completion, because that is when an operator has lost the password.

## Changing and rotating passwords

`POST /auth/accounts/{username}/reset-password` changes either password on every deployment, and is the console's one password action for each. The changed password works at the next sign-in, and the engine keeps it where that account's password lives so a restart does not undo it:

- `admin`: the live account store and its whole account doc at `governance/rbac/accounts/<admin>.yaml`. With gitops off, the live account store alone.
- `breakglass`: its bcrypt hash at `governance/settings/auth.yaml`, which every boot seeds the account from. With gitops off there is no `breakglass` account.

A deployment that commits straight to main (dev, solo, auto-merge) is done at once. Production with `DFE_ENGINE_GITOPS_MODE=team` opens a review instead, and the response's `git.pending` holds the PR URL, or the merge command when no forge is configured. `GET /auth/accounts/{username}/git-status` reports when it has merged.

The new password holds across a restart while the review is open, which is until it merges or its branch is deleted. From then on main's hash applies at the next start, whether merged, edited by hand or put back by a `git revert`. A revert also overrides a review opened before it. So does merging a branch that changed the hash and put it back, or setting a file merged with conflict markers to the hash that merge brought in. Merging another review but keeping main's hash isn't a revert. An engine started on an empty auth directory takes main's copy.

An engine that can't read the deploy repo or the account's file on main at its start keeps the live password and logs a warning with the account. It checks again every `DFE_ENGINE_GITOPS_CONVERGE_INTERVAL_SECONDS` (60 by default) until it can. A file that doesn't load on a review branch or in an older commit is logged and skipped.

`POST /auth/accounts/{admin}/rotate-password` changes the value the deployment injects, not the live password. It writes the deployment's secret store when `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD_SECRET_PATH` is set. Otherwise it answers 501 with the command that changes it where the deployment keeps it (`store_command`):

- `kubectl patch secret` on kubernetes.
- An edit of `env/engine.env` then `make up` for a docker checkout.
- The deployer's own `DFE_ENGINE_DEPLOYMENT_ROTATION_COMMAND`.

The next boot issues the rotated value with a forced change. The engine never writes the password into its YAML store. The rotated password faces the two rules that gate startup, 12 characters minimum and never the default, so a rotation cannot lock the deployment out of its next boot. Either is a 422 naming the field. Any other account answers 400 `not_store_backed` and is reset instead.

The console never retires `admin`: its first login replaces the minted password, and from then on it is reset like any other account. `POST /api/v1/auth/setup/retire-admin` remains for an operator with a policy to disable it once the deployment has another admin. Retiring disables `admin`, which moves its session marker, so every token already issued to it is refused from the next request.

## The last admin

Setup's `first_user` step completes only once an enabled account other than `admin` and `breakglass` holds a system-scope group carrying the `admin` role.

A write that leaves no usable system admin is refused with `409 last_admin` (SCIM answers `409`). That covers disabling, blocking, deleting or demoting an account, unlinking its sign-in, and a group write that drops members, removes `admin` from its roles, moves its link or deletes it. Usable means enabled, unblocked and past any issued password. `breakglass` never counts, so a working recovery credential can't stand in for the last normal admin. `admin` counts while it can sign in.
