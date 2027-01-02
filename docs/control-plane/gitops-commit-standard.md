<!-- Project: dfe-engine -->
# DFE GitOps Commit Standard

The governed-ops engine enforces this standard in code (`src/dfe_engine/gitcrud/commit_policy.py`). It follows the OpenGitOps principles and Argo CD's best practice, amended for DFE's rule that the repo alone can drive a deployment.

It governs the machine commits dfe-engine makes to a deployment's gitops repo, through the governed-ops API and the gitops writer. Human source-code commits to dfe-* repos follow the hyperi-ai CI standard (Conventional Commits, semantic-release). Deploy-repo commits are operational state changes and never trigger a release.

## Principles and layout

The OpenGitOps four, plus our survivability rule:

1. Declarative: desired state is YAML in git, never imperative cluster calls.
2. Versioned and immutable: git history is the source of truth. Pin every image and chart by tag or SHA, with no `latest` and no floating refs.
3. Pulled automatically: Argo CD pulls, and the engine never runs `kubectl apply`.
4. Continuously reconciled: auto-sync and self-heal are on, so drift is reverted.
5. Survivable: with the engine and the UI dead, the repo still drives and manages DFE, because every config change the engine makes is a git commit.

The repository layout:

- The deploy repo is separate from the source repos, so access is separate and there is no CI to commit to CI loop.
- One deploy repo per deployment. The engine writes `values/` (app-instance overlays), `infra/` (cluster and platform overlays), `config/` (sources, schemas, hunts, rules, the library), `packs/` (the [install records](packs.md)) and `governance/` (`src/dfe_engine/gitcrud/registry.py`).
- The tracked branch is `main` (`DFE_ENGINE_GITOPS_BRANCH`). There are no environment branches: a second environment is a second deployment with a separate repo.

## Commit conventions

The subject is `type(scope): summary`, ASCII, 50 characters at most, imperative. The type is a gitops-operational type, never a release type: `cfg` (a config or helm-var change), `hunt`, `rule`, `rbac`, `action` (a defined-action invocation), `ops` (restart, scale, rollback), `schema`, `seed` or `lifecycle` (a service set running, paused or stopped). The scope is the resource, for example `cfg(receiver-default-values)`, `hunt(bruteforce)` or `action(receiver-surge)`. When the subject would overrun, the summary is cut first, and the scope is cut too when the type and scope alone pass 50 characters.

The engine writes no prose body. The audit trailers follow the subject, and `[skip ci]` closes the message of a commit made straight to `main`, because the deploy repo's release workflow runs on every push to `main`. A review branch's commit leaves it out, because GitHub skips the checks of a PR whose head commit has it. One logical change is one commit, so a defined action that touches N vars is one commit. A helm-var write reads:

```text
cfg(receiver-default-values): set maxReplicaCount

DFE-Actor: alice@example.com
DFE-Role: helmvars:write
DFE-Base-Revision: 9c1d...

[skip ci]
```

`DFE-Action`, `DFE-Request-Id` and `DFE-Audit-Id` are added when the write has them. Author and committer are both the engine's configured git identity (`src/dfe_engine/gitops/repo.py` `_commit`), and the acting principal is the `DFE-Actor` trailer.

The gitcrud engine enforces the conventions:

- `build_message` writes every subject and its trailers from the request context (actor, role, action, request id, base SHA, audit id), so callers cannot hand-write a message.
- `route_write` picks direct or PR from the environment and `gitops.mode`.
- `validate_subject` rejects a non-ASCII or multi-line subject, one over 50 characters, and a type outside the allowed set. `validate_write` rejects an unpinned image ref (`latest`, or no tag and no `@sha256` digest) and a `replicaCount` KEDA owns.

## Direct commit or PR is a policy decision

Argo CD's best practice is PRs for production-controlling branches, enforced at the git level. We honour it through the environment and `gitops.mode` rather than by blocking the engine.

- Direct-commit mode (a dev `DFE_ENGINE_ENV` or `gitops.mode: solo`, protected vars and the `governance` class included): the engine commits to `main` and Argo CD auto-syncs. The RBAC check and the audit trail are the gate.
- PR mode (a production environment with `gitops.mode: team`): the engine commits to a short-lived branch `dfe/<class>/<resource>/<request-id>` and opens a PR through the git provider's REST API, Forgejo, GitHub or GitLab, over scalo's `HttpClient` (`src/dfe_engine/gitcrud/forge.py`). A required approval merges it, and branch protection lives at the git level.
- The same change sent again by the same caller answers with the review it already has. If that PR was closed, a new one opens on the same branch. An account change must carry the same `X-Request-ID` too, because its commit names the request.
- A new rule or hunt goes to one fixed branch per name, `dfe/<class>/<resource>/new-<digest>`, so the first replica to push it takes the name. The name stays taken until the review merges or its branch is deleted.
- Dev and solo commit direct whether the auto-merge setting (`governance/settings/gitops.yaml`) is on or off.
- Sources, derived schemas, hunts, rules, app overlays and [packs](packs.md) take this path, a pack's whole change on one branch. With no forge configured, a production team-mode write of a source, derived schema, hunt, rule or pack still goes to the branch, never to `main`, and takes effect once merged, while an app overlay write is rejected with 409 `review_required`.
- Once a source deploy's review merges, the engine applies the deploy and commits the app overlays it compiles from the sources on `main` straight to `main`, each carrying a `DFE-Follows-Review: sources/<name>@<version>` trailer. An operator's overlay write and every other reconcile still go to review.
- Short-lived branches are deleted on merge, and `main` is the one permanent branch.

## Concurrency and rollback

- The commit SHA is the version token (`If-Match`). A stale base answers 409 with the current doc and revision, so the caller can build a 3-way diff (`ConcurrencyConflictError` in `src/dfe_engine/gitcrud/engine.py`).
- Roll forward only. A rollback is `git revert` or the prior tag pinned, never an Argo CD rollback, which auto-sync undoes, and never `--force` or a history rewrite on `main`, which makes Argo CD thrash. A revert is a normal commit under this standard.
- A non-fast-forward push (another writer pushed first) pulls, re-evaluates, then retries or surfaces the conflict. A new rule or hunt is written only if its file is still absent after the pull, so it never replaces another. Git is the one shared coordination point.
- A deploy repo that can't be cloned at start answers 503 to every read and write of it. The engine retries after `gitops.attach_retry_seconds`, doubling to `gitops.attach_retry_max_seconds`, and takes the repo up without a restart. The setup status and every local sign-in but the local admin's ([Sign-in while the deploy repo can't be read](rbac-sign-in.md#sign-in-while-the-deploy-repo-cant-be-read)) answer meanwhile.
- A failed rollback holds the clone until it is put right, which the next write tries first. That write answers 503 while it can't, with `gitops.attach_retry_seconds` as `Retry-After`, and 409 `conflict` once it has, so the caller reads again and resends.
- The engine does not sign its commits, and neither the engine nor dfe-infra configures Argo CD's `sourceIntegrity` verification. Provenance rests on the `DFE-*` trailers, the audit log and the forge's branch protection.

## Self-heal and controller fields

- Never write a field an in-cluster controller owns under self-heal. KEDA owns `replicas`, so a scale sets `keda.minReplicaCount` and `keda.maxReplicaCount`, never `replicaCount`. Declare `ignoreDifferences` for any dynamic field before self-heal is turned on.
- The exception is a document that sets `keda.enabled: false`. Nothing owns the count there, and `replicaCount` is the one way to set it. An unset flag is the chart default, which the engine reads off the app manifest (`keda_by_default` in `src/dfe_engine/appmgmt/scaling.py`): an overlay in `values/` of a `scale_deployed` app, or one the catalogue cannot place, is read as KEDA-driven, while a platform chart in `infra/` is not unless the document enables KEDA.
- `validate_write` and `validate_revert` (`src/dfe_engine/gitcrud/commit_policy.py`) check the document a write leaves behind and reject only the violations the write adds, so a document that breaks a rule still takes the write that repairs it.
- dfe-infra's ApplicationSets run auto-sync with self-heal on. Prune is on for the layer-2 app, data, edge, platform and deploy-repo sets and off for the add-ons and scale sets (`argocd/appsets/*.yaml` in dfe-infra).

## References

- OpenGitOps Principles (CNCF): <https://github.com/open-gitops/documents/blob/main/PRINCIPLES.md>
- Argo CD Best Practices (env folders not branches, config and source repos split): <https://argo-cd.readthedocs.io/en/stable/user-guide/best_practices/>
- Argo CD Auto-Sync (self-heal, prune, roll-forward): <https://argo-cd.readthedocs.io/en/latest/user-guide/auto_sync/>
- Argo CD anti-patterns (PRs over direct commits, pin bases): <https://codefresh.io/blog/argo-cd-anti-patterns-for-gitops/>
- Argo CD signature verification (GnuPG deprecated, sourceIntegrity): <https://argo-cd.readthedocs.io/en/latest/user-guide/gpg-verification/>
- Conventional Commits: <https://www.conventionalcommits.org/en/v1.0.0/>
