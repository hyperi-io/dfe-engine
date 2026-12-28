#  Project:      dfe-engine
#  File:         packs/orgs.py
#  Purpose:      Take a deleted org off the install record of each pack
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""An install record names its orgs, so a later org of the same name would be given its packs."""

from typing import Any

from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitops.repo import GitopsUnavailableError
from dfe_engine.hunts.customers import CUSTOMER_TENANT_IDS, hunt_customers
from dfe_engine.hunts.deploy_repo import read_mapping
from dfe_engine.packs.record import (
    RECORD_CLASS,
    InstallRecord,
    content_hash,
    read_object,
    scan_records,
)

_HUNTS = "hunts"
_ENGINE_PATHS = (CUSTOMER_TENANT_IDS,)


def remove_org_from_packs(*, actor: str, crud: GitCrud, org: str) -> list[str]:
    """Take *org* off every install record that parses, and its hunts, as one commit to main.

    A pack left with no org keeps its objects, and its next update has to name one. A hunt
    left with none runs nothing. The console takes the pack off the org's team on the next
    pass.

    Args:
        actor: Who the commit and the audit events name.
        crud: The deploy repo.
        org: The org's name.

    Returns:
        The packs it was taken off.

    Raises:
        DeployRepoBusyError: The deploy repo kept changing under it.
        GitopsUnavailableError: Its remote didn't answer, so what main holds isn't known.
    """
    message = build_message(
        CommitContext(
            ctype="cfg",
            scope=f"org-{org}",
            summary="take org off its packs",
            actor=actor,
            role="packs:write",
        )
    )

    def take_off() -> dict[str, InstallRecord]:
        if not crud.repo.follow_remote():
            raise GitopsUnavailableError("the deploy repo's remote didn't answer")
        docs: list[tuple[str, str, dict[str, Any]]] = []
        left: dict[str, InstallRecord] = {}
        with crud.reading():
            head = crud.head_revision()
            for name, record in scan_records(crud).good.items():
                hunts = _hunts_without(crud, record, org)
                if org not in record.orgs and not hunts:
                    continue
                left[name] = record.model_copy(
                    update={
                        "orgs": tuple(o for o in record.orgs if o != org),
                        "objects": tuple(
                            owned.model_copy(update={"hash": hunts[owned.id][1]})
                            if owned.kind == _HUNTS and owned.id in hunts
                            else owned
                            for owned in record.objects
                        ),
                    }
                )
                docs.append((RECORD_CLASS, name, left[name].to_doc()))
                docs += [(_HUNTS, hunt, doc) for hunt, (doc, _) in hunts.items()]
        crud.put_many(docs, actor, message, base_revision=head)
        return left

    left = crud.retry_on_conflict(take_off)
    for name, record in left.items():
        details = {"org_removed": org, "orgs": list(record.orgs)}
        audit_resource_change(actor, "pack", name, "updated", details)
    return sorted(left)


def _hunts_without(
    crud: GitCrud, record: InstallRecord, org: str
) -> dict[str, tuple[dict[str, Any], str]]:
    """Return each of the pack's hunts naming *org* as it is without it, and the hash to record.

    An edited hunt keeps the hash it had, so it still reads as edited.
    """
    found: dict[str, tuple[dict[str, Any], str]] = {}
    for owned in record.objects:
        if owned.kind != _HUNTS:
            continue
        stored = read_object(crud, (_HUNTS, owned.id), _ENGINE_PATHS)
        if stored is None or stored.doc is None or org not in hunt_customers(stored.doc):
            continue
        customers = [name for name in hunt_customers(stored.doc) if name != org]
        ids = stored.doc.get(CUSTOMER_TENANT_IDS)
        kept = {k: v for k, v in ids.items() if k != org} if isinstance(ids, dict) else {}
        doc = {**stored.doc, "customers": customers, CUSTOMER_TENANT_IDS: kept}
        edited = stored.hash != owned.hash
        found[owned.id] = doc, owned.hash if edited else content_hash(doc, _ENGINE_PATHS)
    return found


def reviews_naming(crud: GitCrud, org: str) -> list[str]:
    """Return each review branch not yet merged that gives a pack to *org*.

    Raises:
        GitopsRemoteError: The deploy repo's review branches could not be fetched.
    """
    directory = crud.resource_class(RECORD_CLASS).directory
    pending = crud.repo.review_branch_files(directory, holds=lambda _b, _f, read: org in read())
    return sorted({f.branch for f in pending if org in (read_mapping(f.content).get("orgs") or [])})
