#  Project:      dfe-engine
#  File:         feeds/orgs.py
#  Purpose:      Take a deleted org off rule groups, choices and generated hunts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each names orgs, so a later org of the same name would be given their rules."""

from typing import Any

from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.feeds.change import (
    hunt_names_org,
    hunt_without_org,
    is_hunt_whole,
    is_version_whole,
)
from dfe_engine.feeds.store import (
    CHOICES,
    GROUPS,
    HUNTS,
    RULES,
    listed,
    read_feed_files,
)
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.hunts.rule_names import is_feed_rule, is_generated_hunt
from dfe_engine.yaml_utils import STORED_YAML_ERRORS


def remove_org_from_feeds(*, actor: str, crud: GitCrud, org: str) -> list[str]:
    """Take *org* off every group, choice and generated hunt, as one commit to main.

    A hunt that can't be read stays as it is, and the pass leaves it alone too.

    Args:
        actor: Who the commit and the audit events name.
        crud: The deploy repo.
        org: The org's name.

    Returns:
        The files changed, each as ``kind/name``.

    Raises:
        BrokenFileError: A group or choice doesn't parse, so whether it names the org
            can't be told.
        DeployRepoBusyError: The deploy repo kept changing under it.
        OSError: A directory of it can't be listed.
    """
    message = build_message(
        CommitContext(
            ctype="cfg",
            scope=f"org-{org}",
            summary="take org off its rule groups",
            actor=actor,
            role="rule_groups:write",
        )
    )

    def take_off() -> list[str]:
        head = crud.head_revision()
        writes, deletions = _without(crud, org)
        if writes or deletions:
            crud.put_many(writes, actor, message, deletions=deletions, base_revision=head)
        return sorted(f"{kind}/{name}" for kind, name, *_ in [*writes, *deletions])

    changed = crud.retry_on_conflict(take_off)
    for path in changed:
        kind, _, name = path.partition("/")
        audit_resource_change(actor, kind, name, "updated", {"org_removed": org})
    return changed


def _without(
    crud: GitCrud, org: str
) -> tuple[list[tuple[str, str, dict[str, Any]]], list[tuple[str, str]]]:
    """The writes and deletions that leave no file naming *org*."""
    writes: list[tuple[str, str, dict[str, Any]]] = []
    deletions: list[tuple[str, str]] = []
    with crud.reading():
        files = read_feed_files(crud)
        for broken in files.broken:
            if broken.path.startswith((f"{GROUPS}/", f"{CHOICES}/")):
                raise broken
        for name, group in files.groups.items():
            if org in group.orgs:
                writes.append((GROUPS, name, group.without_org(org).to_doc()))
        for (feed, item), choice in files.choices.items():
            if (left := choice.without_org(org)) == choice:
                continue
            if left.empty:
                deletions.append((CHOICES, f"{feed}/{item}"))
            else:
                writes.append((CHOICES, f"{feed}/{item}", left.to_doc()))
        for name in listed(crud, HUNTS):
            try:
                hunt = crud.get(HUNTS, name)
            except STORED_YAML_ERRORS:
                continue
            if not (is_generated_hunt(name, hunt) and is_hunt_whole(hunt)):
                continue
            if not hunt_names_org(hunt, org):
                continue
            left_hunt = hunt_without_org(hunt, org)
            if left_hunt is None:
                deletions.append((HUNTS, name))
            else:
                writes.append((HUNTS, name, left_hunt))
        for name in listed(crud, RULES):
            try:
                rule = crud.get(RULES, name)
            except STORED_YAML_ERRORS:
                continue
            waiting = rule.get("next")
            if not (is_feed_rule(rule) and is_version_whole(waiting)):
                continue
            kept = {
                key: {other: count for other, count in waiting[key].items() if other != org}
                for key in ("counts", "was")
                if org in waiting.get(key, {})
            }
            if kept:
                writes.append((RULES, name, {**rule, "next": {**waiting, **kept}}))
    return writes, deletions
