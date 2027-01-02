#  Project:      dfe-engine
#  File:         packs/orgs.py
#  Purpose:      Take a deleted org off the install record of each pack
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""An install record names its orgs, so a later org of the same name would be given its packs."""

import re
from typing import Any

from pydantic import ValidationError

from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.feeds.models import RuleChoice, RuleGroup
from dfe_engine.feeds.store import CHOICES, GROUPS
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitops.repo import GitopsUnavailableError
from dfe_engine.hunts.customers import CUSTOMER_TENANT_IDS, hunt_customers
from dfe_engine.hunts.deploy_repo import read_mapping
from dfe_engine.packs.record import (
    RECORD_CLASS,
    InstallRecord,
    Ref,
    content_hash,
    read_object,
    scan_records,
)

_HUNTS = "hunts"
_ENGINE_PATHS = (CUSTOMER_TENANT_IDS,)


def remove_org_from_packs(*, actor: str, crud: GitCrud, org: str) -> list[str]:
    """Take *org* off every install record that parses, and its objects, as one commit to main.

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
                changed = _objects_without(crud, record, org)
                if org not in record.orgs and not changed:
                    continue
                left[name] = record.model_copy(
                    update={
                        "orgs": tuple(o for o in record.orgs if o != org),
                        "objects": tuple(
                            owned.model_copy(update={"hash": changed[owned.kind, owned.id][1]})
                            if (owned.kind, owned.id) in changed
                            else owned
                            for owned in record.objects
                        ),
                    }
                )
                docs.append((RECORD_CLASS, name, left[name].to_doc()))
                docs += [(*ref, doc) for ref, (doc, _) in changed.items()]
        crud.put_many(docs, actor, message, base_revision=head)
        return left

    left = crud.retry_on_conflict(take_off)
    for name, record in left.items():
        details = {"org_removed": org, "orgs": list(record.orgs)}
        audit_resource_change(actor, "pack", name, "updated", details)
    return sorted(left)


def _hunt_without(doc: dict[str, Any], org: str) -> dict[str, Any] | None:
    """Return a hunt without *org*, None where it doesn't name it."""
    if org not in hunt_customers(doc):
        return None
    customers = [name for name in hunt_customers(doc) if name != org]
    ids = doc.get(CUSTOMER_TENANT_IDS)
    kept = {k: v for k, v in ids.items() if k != org} if isinstance(ids, dict) else {}
    return {**doc, "customers": customers, CUSTOMER_TENANT_IDS: kept}


def _group_without(doc: dict[str, Any], org: str) -> dict[str, Any] | None:
    """Return a rule group without *org*, None where it doesn't name it or isn't valid."""
    try:
        group = RuleGroup.model_validate(doc)
    except ValidationError:
        return None
    return group.without_org(org).to_doc() if org in group.orgs else None


# How each kind of object that names orgs loses one, and the dot-paths the engine writes.
_WITHOUT = {_HUNTS: (_hunt_without, _ENGINE_PATHS), GROUPS: (_group_without, ())}
KINDS_NAMING_ORGS = frozenset(_WITHOUT)


def _objects_without(
    crud: GitCrud, record: InstallRecord, org: str
) -> dict[Ref, tuple[dict[str, Any], str]]:
    """Return each of the pack's objects naming *org* as it is without it, and the hash to record.

    An edited one keeps the hash it had, so it still reads as edited.
    """
    found: dict[Ref, tuple[dict[str, Any], str]] = {}
    for owned in record.objects:
        if owned.kind not in _WITHOUT:
            continue
        without, paths = _WITHOUT[owned.kind]
        ref = (owned.kind, owned.id)
        stored = read_object(crud, ref, paths)
        if stored is None or stored.doc is None or (doc := without(stored.doc, org)) is None:
            continue
        edited = stored.hash != owned.hash
        found[ref] = doc, owned.hash if edited else content_hash(doc, paths)
    return found


def _names_org(cls_name: str, text: str, org: str) -> bool:
    """Whether a pack's record, a rule group or a choice is for *org*, or may be."""
    doc = read_mapping(text)
    if not doc:
        # It doesn't read, so its words tell.
        return re.search(rf"(?<![\w.-]){re.escape(org)}(?![\w.-])", text) is not None
    if cls_name != CHOICES:
        orgs = doc.get("orgs") or []
        return not isinstance(orgs, list) or org in orgs
    try:
        choice = RuleChoice.model_validate(doc)
    except ValidationError:
        return True
    return choice.without_org(org) != choice


def reviews_naming(crud: GitCrud, org: str) -> list[str]:
    """Return each review branch not yet merged that gives a pack, a rule group or a choice to *org*.

    Raises:
        GitopsRemoteError: The deploy repo's review branches could not be fetched.
    """
    heads = crud.repo.branch_heads()
    return sorted(
        {
            file.branch
            for cls_name in (RECORD_CLASS, GROUPS, CHOICES)
            for file in crud.repo.review_branch_files(
                crud.resource_class(cls_name).directory,
                heads=heads,
                holds=lambda _branch, _file, read: org in read(),
                nested=cls_name == CHOICES,
            )
            if _names_org(cls_name, file.content, org)
        }
    )
