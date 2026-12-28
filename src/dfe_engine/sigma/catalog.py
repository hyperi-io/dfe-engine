#  Project:      dfe-engine
#  File:         sigma/catalog.py
#  Purpose:      id-keyed gitcrud sigma catalogue: upsert/merge, selection, providers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The sigma rule CRUD catalogue over gitcrud - one id-keyed store for every feed.

Every provider (and the default import file) UPSERTs its normalised rules into ONE
gitcrud-backed store keyed by the sigma `id` UUID, so import is idempotent and
history/survivability come free (spec section G):

  * new id                       -> ADD
  * unchanged (same content)     -> SKIP (no commit)
  * upstream changed, no local edit  -> UPDATE to upstream
  * upstream changed AFTER a local edit -> MERGE, local-edit-wins, drift recorded

The merge is a deep_merge with the incoming upstream rule as the base and the
operator's local edits as the override that wins - so a re-import never clobbers
a local edit. Each stored rule carries provenance
{origin, upstream_modified, local_edited, drift, source_ref}.

Three gitcrud classes live in a sigma-local registry (NOT the shared
default_registry, whose class set is asserted elsewhere) over the SAME deploy repo:
  * sigma_rules      - one YAML doc per rule (key = id)
  * sigma_selections - a single 'selected' list doc (the meta-level curation list)
  * sigma_providers  - one YAML doc per provider config
"""

import asyncio
import copy
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from dfe_engine.gitcrud import GitCrud, ResourceClass, ResourceClassRegistry, ResourceNotFoundError
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.routing import GovernedWrites, WritePosture
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, deep_merge

from .providers import ProviderConfig, ProviderKind, SigmaProvider, SigmaRuleDoc

RULES_CLASS = "sigma_rules"
SELECTIONS_CLASS = "sigma_selections"
PROVIDERS_CLASS = "sigma_providers"
_SELECTION_DOC = "selected"  # single list doc holding the curated selection


def sigma_registry() -> ResourceClassRegistry:
    """The sigma gitcrud classes, all governed by the ``sigma`` RBAC prefix."""
    return ResourceClassRegistry(
        [
            ResourceClass(RULES_CLASS, "sigma/rules", rbac_prefix="sigma"),
            ResourceClass(SELECTIONS_CLASS, "sigma/selections", rbac_prefix="sigma"),
            ResourceClass(PROVIDERS_CLASS, "sigma/providers", rbac_prefix="sigma"),
        ]
    )


def _sigma_crud(base: GitCrud) -> GitCrud:
    """A GitCrud over the SAME repo as ``base`` but with the sigma class registry."""
    return GitCrud(base.repo, sigma_registry())


def _msg(scope: str, summary: str, actor: str) -> str:
    """A conforming, attributed commit message (type 'cfg' - sigma maps there)."""
    return build_message(CommitContext(ctype="cfg", scope=scope, summary=summary, actor=actor))


def _same(a: Any, b: Any) -> bool:
    """Order-independent value equality that survives the YAML date round-trip.

    ruamel's safe loader resolves an ISO date scalar (``2023-01-01``) back to a
    datetime.date, while a freshly-normalised doc holds the isoformat STRING. A
    naive ``==`` would then report a phantom change on every re-sync and defeat the
    skip/no-op contract. json.dumps(default=str) coerces BOTH sides to the same
    canonical text, so only a REAL content change compares unequal.
    """
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


# ---- sync report --------------------------------------------------------------


@dataclass
class SyncReport:
    """Outcome of importing a batch of provider docs into the catalogue."""

    source: str
    total: int = 0
    added: int = 0
    updated: int = 0
    skipped: int = 0
    merged: int = 0
    committed: bool = False
    commit_sha: str | None = None
    review_required: bool = False
    pr_url: str | None = None
    review_branch: str | None = None
    warnings: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        """The import report as a plain dict."""
        return {
            "source": self.source,
            "total": self.total,
            "added": self.added,
            "updated": self.updated,
            "skipped": self.skipped,
            "merged": self.merged,
            "committed": self.committed,
            "commit_sha": self.commit_sha,
            "review_required": self.review_required,
            "pr_url": self.pr_url,
            "review_branch": self.review_branch,
            "warnings": self.warnings or [],
        }


# ---- rule catalogue store -----------------------------------------------------


def stored_provenance(doc: Any) -> dict[str, Any]:
    """The provenance of a catalogue file, empty where the file holds none."""
    provenance = doc.get("provenance") if isinstance(doc, dict) else None
    return provenance if isinstance(provenance, dict) else {}


class SigmaCatalogStore:
    """CRUD over the id-keyed sigma rule catalogue (gitcrud sigma_rules)."""

    def __init__(self, crud: GitCrud, *, posture: WritePosture | None = None) -> None:
        self._crud = _sigma_crud(crud)
        self.writes = GovernedWrites(self._crud, posture=posture)

    # -- reads --

    def list_ids(self) -> list[str]:
        """Every catalogued rule id."""
        return self._crud.list(RULES_CLASS)

    def get_rule(self, rule_id: str) -> dict[str, Any]:
        """The full stored rule doc ({id, title, rule, provenance}). Raises if absent."""
        return self._crud.get(RULES_CLASS, rule_id)

    def exists(self, rule_id: str) -> bool:
        """Whether the catalogue holds *rule_id*."""
        try:
            self._crud.get(RULES_CLASS, rule_id)
            return True
        except ResourceNotFoundError:
            return False

    def summaries(self) -> list[dict[str, Any]]:
        """Lightweight rows for the catalogue list (no full detection payload).

        A file that can't be read is a row with its id alone.
        """
        out: list[dict[str, Any]] = []
        for rule_id in self.list_ids():
            try:
                doc = self._crud.get(RULES_CLASS, rule_id)
            except ResourceNotFoundError:
                continue
            except STORED_YAML_ERRORS:
                doc = {}
            if not isinstance(doc, dict):
                doc = {}
            prov = stored_provenance(doc)
            out.append(
                {
                    "id": as_text(doc.get("id")) or rule_id,
                    "title": as_text(doc.get("title")) or "",
                    "origin": as_text(prov.get("origin")) or "",
                    "upstream_modified": as_text(prov.get("upstream_modified")),
                    "local_edited": bool(prov.get("local_edited", False)),
                    "drift": bool(prov.get("drift", False)),
                }
            )
        return out

    # -- provider import (idempotent upsert) --

    def _stored_from_doc(self, doc: SigmaRuleDoc) -> dict[str, Any]:
        return {
            "id": doc.id,
            "title": doc.title,
            "rule": doc.rule,
            "provenance": {
                "origin": doc.origin,
                "upstream_modified": doc.change_key,
                "local_edited": False,
                "drift": False,
                "source_ref": doc.source_ref,
            },
        }

    def _merge_local(self, existing: dict[str, Any], doc: SigmaRuleDoc) -> dict[str, Any]:
        """Local-edit-wins merge: upstream is the base, the operator's edits override.

        Same existing-wins deep_merge as the gitops publish merge - a shared key
        keeps the operator's value. A brand-new upstream key still lands. Drift is
        recorded when the upstream change signal moved.
        """
        existing_rule = existing.get("rule", {}) or {}
        # The operator's lists (tags, references, detection values) replace upstream's
        # wholesale, so a re-sync neither duplicates items nor reinstates removed ones.
        merged_rule = deep_merge(copy.deepcopy(doc.rule), copy.deepcopy(existing_rule))
        prev = existing.get("provenance", {}) or {}
        new_upstream = doc.change_key
        return {
            "id": doc.id,
            # keep the operator's (possibly edited) title, not the upstream one
            "title": existing.get("title", doc.title),
            "rule": merged_rule,
            "provenance": {
                "origin": prev.get("origin", doc.origin),
                "upstream_modified": new_upstream,
                "local_edited": True,
                # STICKY drift: once flagged, drift stays set until an
                # operator action clears it (edit_rule / adopt_rule). Recomputing
                # from scratch each sync would self-clear the flag on the very next
                # poll (upstream unchanged -> False), erasing the review signal
                # before an operator ever sees it.
                "drift": bool(prev.get("drift", False))
                or (as_text(new_upstream) != as_text(prev.get("upstream_modified"))),
                "source_ref": prev.get("source_ref", doc.source_ref),
            },
        }

    def import_docs(
        self, docs: list[SigmaRuleDoc], actor: str, *, source: str = "", warnings=None
    ) -> SyncReport:
        """Idempotent UPSERT of a batch of normalised docs in ONE commit.

        Only changed rules are written (via a single put_many), so a
        re-sync of unchanged rules produces NO commit. Counts are classified before
        the write: add / update / skip / merge (local-edit-preserving).
        """
        existing_names = set(self._crud.list(RULES_CLASS))
        report = SyncReport(source=source or "", warnings=list(warnings or []))
        writes: list[tuple[str, str, dict]] = []
        seen: set[str] = set()

        for doc in docs:
            if doc.id in seen:  # duplicate id inside one fetch - first wins
                continue
            seen.add(doc.id)
            new_stored = self._stored_from_doc(doc)

            if doc.id not in existing_names:
                writes.append((RULES_CLASS, doc.id, new_stored))
                report.added += 1
                continue

            existing = self._crud.get(RULES_CLASS, doc.id)
            local_edited = bool((existing.get("provenance", {}) or {}).get("local_edited", False))
            if not local_edited:
                if _same(existing, new_stored):
                    report.skipped += 1
                else:
                    writes.append((RULES_CLASS, doc.id, new_stored))
                    report.updated += 1
            else:
                merged = self._merge_local(existing, doc)
                if _same(existing, merged):
                    report.skipped += 1
                else:
                    writes.append((RULES_CLASS, doc.id, merged))
                    report.merged += 1

        report.total = len(seen)
        if writes:
            scope = (source or "sigma")[:20]
            message = _msg(scope, f"import {len(writes)} rules", actor)
            result = self.writes(
                RULES_CLASS,
                f"import-{scope}",
                actor,
                message,
                lambda branch: self._crud.put_many(writes, actor, message, branch=branch),
            )
            report.committed = result.changed
            report.commit_sha = result.commit_sha
            report.review_required = result.review_required
            report.pr_url = result.pr_url
            report.review_branch = result.branch
        return report

    # -- operator edits --

    def edit_rule(
        self, rule_id: str, rule: dict[str, Any], actor: str, *, title: str | None = None
    ) -> dict[str, Any]:
        """Replace a rule's content and mark it locally edited (survives re-imports).

        Setting local_edited=True is what makes a later provider re-import preserve
        this edit instead of overwriting it. Raises ResourceNotFoundError if absent.
        """
        doc = self._crud.get(RULES_CLASS, rule_id)
        doc["rule"] = rule
        if title is not None:
            doc["title"] = title
        prov = doc.setdefault("provenance", {})
        prov["local_edited"] = True
        # The operator has acted on the rule -> the catalogue-drift review signal is
        # resolved (sticky drift is cleared only by an operator action).
        prov["drift"] = False
        message = _msg(rule_id[:20], "edit", actor)
        self.writes(
            RULES_CLASS,
            rule_id,
            actor,
            message,
            lambda branch: self._crud.put(
                RULES_CLASS, rule_id, doc, actor, message=message, branch=branch
            ),
        )
        return doc

    def adopt_rule(self, rule_id: str, actor: str) -> dict[str, Any]:
        """Detach a rule from upstream (local_edited=True) without changing content.

        An 'adopted' rule is pinned to its current content - a subsequent provider
        sync records drift but never overwrites it.
        """
        doc = self._crud.get(RULES_CLASS, rule_id)
        prov = doc.setdefault("provenance", {})
        # Adopting resolves any pending catalogue-drift review signal. Clear
        # drift even when already local_edited, so an explicit adopt acknowledges it.
        drift_pending = bool(prov.get("drift", False))
        if not prov.get("local_edited", False) or drift_pending:
            prov["local_edited"] = True
            prov["drift"] = False
            message = _msg(rule_id[:20], "adopt", actor)
            self.writes(
                RULES_CLASS,
                rule_id,
                actor,
                message,
                lambda branch: self._crud.put(
                    RULES_CLASS, rule_id, doc, actor, message=message, branch=branch
                ),
            )
        return doc

    def delete_rule(self, rule_id: str, actor: str) -> None:
        """Remove a rule from the catalogue (raises if absent)."""
        message = _msg(rule_id[:20], "delete", actor)
        self.writes(
            RULES_CLASS,
            rule_id,
            actor,
            message,
            lambda branch: self._crud.delete(
                RULES_CLASS, rule_id, actor, message=message, branch=branch
            ),
        )


# ---- selection store (the meta-level 'which rules to implement' list) ----------


class SigmaSelectionStore:
    """CRUD over the curated selection list - which catalogued rules to implement."""

    def __init__(self, crud: GitCrud, *, posture: WritePosture | None = None) -> None:
        self._crud = _sigma_crud(crud)
        self.writes = GovernedWrites(self._crud, posture=posture)

    def list_selected(self) -> list[str]:
        """The ids of the selected rules."""
        try:
            doc = self._crud.get(SELECTIONS_CLASS, _SELECTION_DOC)
        except ResourceNotFoundError:
            return []
        return list(doc.get("rules", []) or [])

    def is_selected(self, rule_id: str) -> bool:
        """Whether *rule_id* is selected."""
        return rule_id in set(self.list_selected())

    def _write(self, ids: list[str], actor: str, summary: str) -> None:
        message = _msg("selected", summary, actor)
        self.writes(
            SELECTIONS_CLASS,
            _SELECTION_DOC,
            actor,
            message,
            lambda branch: self._crud.put(
                SELECTIONS_CLASS,
                _SELECTION_DOC,
                {"rules": sorted(set(ids))},
                actor,
                message=message,
                branch=branch,
            ),
        )

    def select(self, rule_id: str, actor: str) -> bool:
        """Add a rule to the selection. Returns False if it was already selected."""
        ids = self.list_selected()
        if rule_id in ids:
            return False
        ids.append(rule_id)
        self._write(ids, actor, f"select {rule_id[:20]}")
        return True

    def deselect(self, rule_id: str, actor: str) -> bool:
        """Remove a rule from the selection. Returns False if it was not selected."""
        ids = self.list_selected()
        if rule_id not in ids:
            return False
        ids = [i for i in ids if i != rule_id]
        self._write(ids, actor, f"deselect {rule_id[:20]}")
        return True


# ---- provider config store ----------------------------------------------------


def default_provider_configs() -> list[ProviderConfig]:
    """The built-in OOTB providers - SigmaHQ is the default git-repo feed + test case."""
    return [
        ProviderConfig(
            name="sigmahq",
            kind=ProviderKind.GIT_REPO,
            enabled=True,
            poll_interval_seconds=86400,
            options={
                "url": "https://github.com/SigmaHQ/sigma.git",
                "branch": "master",
                "subdir": "rules",
            },
        )
    ]


class SigmaProviderStore:
    """CRUD over provider configs, overlaying the built-in defaults.

    A built-in default (SigmaHQ) is visible OOTB WITHOUT a git write. The first
    mutation (create/update/enable/disable) materialises it into the store. Reads
    are therefore side-effect free.
    """

    def __init__(self, crud: GitCrud, *, posture: WritePosture | None = None) -> None:
        self._crud = _sigma_crud(crud)
        self.writes = GovernedWrites(self._crud, posture=posture)

    def _stored(self) -> dict[str, ProviderConfig]:
        out: dict[str, ProviderConfig] = {}
        for name in self._crud.list(PROVIDERS_CLASS):
            try:
                out[name] = ProviderConfig.model_validate(self._crud.get(PROVIDERS_CLASS, name))
            except ResourceNotFoundError:
                continue
        return out

    def list_configs(self) -> list[ProviderConfig]:
        """Every provider config, a stored one in place of the builtin default."""
        merged = {c.name: c for c in default_provider_configs()}
        merged.update(self._stored())  # a stored override wins over the builtin default
        return [merged[name] for name in sorted(merged)]

    def get_config(self, name: str) -> ProviderConfig:
        """The named provider config, stored or builtin."""
        stored = self._stored().get(name)
        if stored is not None:
            return stored
        for builtin in default_provider_configs():
            if builtin.name == name:
                return builtin
        raise ResourceNotFoundError(f"{PROVIDERS_CLASS}/{name}")

    def save_config(self, config: ProviderConfig, actor: str) -> ProviderConfig:
        """Store a provider config."""
        message = _msg(config.name[:20], "provider config", actor)
        self.writes(
            PROVIDERS_CLASS,
            config.name,
            actor,
            message,
            lambda branch: self._crud.put(
                PROVIDERS_CLASS,
                config.name,
                config.model_dump(mode="json"),
                actor,
                message=message,
                branch=branch,
            ),
        )
        return config

    def set_enabled(self, name: str, enabled: bool, actor: str) -> ProviderConfig:
        """Turn a provider on or off."""
        config = self.get_config(name)
        updated = config.model_copy(update={"enabled": enabled})
        return self.save_config(updated, actor)

    def delete_config(self, name: str, actor: str) -> None:
        """Remove a stored provider config (a built-in default reverts to its default)."""
        message = _msg(name[:20], "delete provider", actor)
        self.writes(
            PROVIDERS_CLASS,
            name,
            actor,
            message,
            lambda branch: self._crud.delete(
                PROVIDERS_CLASS, name, actor, message=message, branch=branch
            ),
        )


# ---- sync orchestration -------------------------------------------------------


async def sync_provider(
    provider: SigmaProvider,
    catalog: SigmaCatalogStore,
    actor: str,
    *,
    since: datetime | None = None,
) -> SyncReport:
    """Fetch from one provider and upsert into the catalogue - the glue for a sync."""
    docs = await provider.fetch(since)
    # import_docs is a SYNC dulwich commit (put_many) - offload it so the sync task
    # never blocks the event loop, matching the offloaded gitcrud API paths.
    return await asyncio.to_thread(
        catalog.import_docs, docs, actor, source=provider.name, warnings=provider.last_warnings
    )


def as_text(value: Any) -> str | None:
    """Coerce a (possibly YAML-date) change signal to a stable string for compare/JSON."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.date().isoformat()
    iso = getattr(value, "isoformat", None)
    return iso() if callable(iso) else str(value)
