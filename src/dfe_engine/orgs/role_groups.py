#  Project:      dfe-engine
#  File:         orgs/role_groups.py
#  Purpose:      The two groups each org carries, its admins and its viewers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The two groups each org carries, its admins and its viewers, the only groups an org account may hold."""

from collections.abc import Iterable, Mapping

from scalo.logger import logger

from dfe_engine.auth.accounts import Account
from dfe_engine.auth.api_keys import APIKeyStore
from dfe_engine.auth.audit import audit_api_key_change
from dfe_engine.auth.groups import Group, GroupStore
from dfe_engine.auth.membership import groups_held
from dfe_engine.auth.models import ORG_ADMIN_ROLE, ORG_VIEWER_ROLE

ORG_ROLES = frozenset({ORG_ADMIN_ROLE, ORG_VIEWER_ROLE})
"""The roles an org account may hold, each only through a group tied to its own org."""


class RoleGroupsLeftError(RuntimeError):
    """An org's admin and viewer groups, or the API keys naming them, could not be removed."""


def _group_name(group: Group) -> str:
    """The name groups are sorted by."""
    return group.name


def _reaches_past(*, group: Group, org: str) -> bool:
    """Whether *group* is tied to, or names, an org other than *org*, which puts that org in its holders' org_ids."""
    tied_elsewhere = (bool(group.scope_org)) and (group.scope_org != org)
    return (tied_elsewhere) or (any(other != org for other in group.org_ids))


def _refused(*, group: Group, org: str) -> bool:
    """Whether an account of *org* may not hold *group*: one reaching past *org*, or granting any role but org roles bound where they reach only *org*."""
    if _reaches_past(group=group, org=org):
        return True
    if not (group.roles):
        return False
    # org_viewer is ``scoped``: bound at system scope it reaches only the orgs its group names, so it must name one. org_admin binds only at its org's scope.
    system_bound = not (group.scope_org)
    unbound = (system_bound) and ((not (group.org_ids)) or (ORG_ADMIN_ROLE in group.roles))
    return (unbound) or (not (set(group.roles) <= ORG_ROLES))


def org_role_breach(*, account_org: str, groups: Iterable[Group], home_org: str) -> str | None:
    """The first of *groups*, by name, an account of *account_org* may not hold, else None.

    An account of your org or of none may hold any group. An org account may hold no group reaching another org, and a group with roles only when they are all org roles reaching its own org: org_admin through a group tied to it, org_viewer also through a system group naming it alone.
    """
    if (not (account_org)) or (account_org == home_org):
        return None
    for group in sorted(groups, key=_group_name):
        if _refused(group=group, org=account_org):
            return group.name
    return None


def org_role_groups_held(
    *, account_org: str, groups: Iterable[Group], home_org: str
) -> list[Group]:
    """*groups* less every one an account of *account_org* may not hold, so its grants never reach past its org."""
    if (not (account_org)) or (account_org == home_org):
        return list(groups)
    return [group for group in groups if not (_refused(group=group, org=account_org))]


def usable_org_admins(
    *,
    accounts: Iterable[Account],
    bindings: Mapping[str, str],
    groups: list[Group],
    org: str,
) -> list[str]:
    """The accounts of *org* that can sign in holding its admins group."""
    admins = f"{org}-admins"
    return [
        account.username
        for account in accounts
        if (account.org == org)
        and (not (account.is_link_record))
        and (not (account.is_soft_deleted))
        and (account.session_denied() is None)
        and (admins in groups_held(account, groups, bindings=bindings))
    ]


def org_role_groups(*, org: str) -> dict[str, str]:
    """Each of *org*'s two groups by name, with the one role it grants."""
    return {f"{org}-admins": ORG_ADMIN_ROLE, f"{org}-viewers": ORG_VIEWER_ROLE}


def is_org_role_group(*, group: Group) -> bool:
    """Whether *group* is one of the two groups the org it is tied to carries."""
    org = group.scope_org
    return (bool(org)) and (group.name in org_role_groups(org=org))


def ensure_org_role_groups(*, group_store: GroupStore, org: str) -> None:
    """Create whichever of *org*'s two groups is missing, tied to *org*."""
    for name, role in org_role_groups(org=org).items():
        if group_store.get(name) is None:
            group_store.create(
                name,
                [role],
                description=f"The {role} role in org {org!r}",
                scope=f"org:{org}",
            )


def _stored(*, group_store: GroupStore, name: str) -> Group | None:
    """The group *name*, or None where no file holds it.

    Raises:
        ValueError: Its file does not load, so it gives its members their roles back once it does.
    """
    group = group_store.get(name)
    if (group is None) and group_store.holds(name):
        raise ValueError(f"Group file of '{name}' does not load")
    return group


def check_org_role_groups(*, group_store: GroupStore, org: str) -> None:
    """Refuse where a file of one of *org*'s two groups does not load.

    Raises:
        RoleGroupsLeftError: One could not be removed as it is.
    """
    try:
        for name in org_role_groups(org=org):
            _stored(group_store=group_store, name=name)
    except Exception as exc:  # whatever stops the read would stop the removal
        raise RoleGroupsLeftError(f"Role groups of org '{org}' can't be read") from exc


def org_group_twin(*, group_store: GroupStore, org: str) -> str | None:
    """A stored group that keeps one of *org*'s two from being made, differing from it only in case."""
    for name in org_role_groups(org=org):
        if not group_store.holds(name) and (twin := group_store.twin(name)) is not None:
            return twin
    return None


def _drop_group(*, group_store: GroupStore, name: str, org: str) -> None:
    """Delete the group *name* where it is tied to *org*."""
    group = _stored(group_store=group_store, name=name)
    if (group is not None) and (group.scope_org == org):
        # A group with members cannot be deleted, so its members are let go first.
        if group.members:
            group_store.update(name, members=[])
        group_store.delete(name)


def drop_org_role_groups(*, group_store: GroupStore, org: str) -> None:
    """Delete *org*'s two groups, leaving a same-named group tied to another org or none.

    Raises:
        RoleGroupsLeftError: A group may still be there with its members.
    """
    try:
        for name in org_role_groups(org=org):
            _drop_group(group_store=group_store, name=name, org=org)
    except Exception as exc:  # whatever stops it, members may be left in the groups
        raise RoleGroupsLeftError(f"Role groups of org '{org}' not removed") from exc


def revoke_org_keys(
    *, actor: str, group_store: GroupStore, key_store: APIKeyStore, org: str
) -> list[str]:
    """Revoke every API key bound to *org* and take its two groups off every other key.

    A key that named no other group is revoked. A same-named group tied to another org or none keeps its keys. So does one whose file does not load, since whose it is can't be told, and the create of an org under this name takes them off first.

    Args:
        actor: Who the audit events name.
        group_store: Where the groups are.
        key_store: Where the keys are.
        org: The org's name.

    Returns:
        The names of the keys revoked.
    """
    gone = set()
    for name in org_role_groups(org=org):
        try:
            group = _stored(group_store=group_store, name=name)
        except ValueError as exc:
            logger.warning(
                "API keys keep a group whose file does not load", group=name, error=str(exc)
            )
            continue
        if (group is None) or (group.scope_org == org):
            gone.add(name)
    revoked = []
    for key in key_store.list():
        if key.org == org:
            try:
                key_store.revoke(key.short_token)
            except KeyError:
                continue  # revoked since it was listed
        else:
            removed, kept = key_store.remove_groups(key.name, gone)
            if not removed:
                continue
            if kept:
                details = {"groups": kept, "removed": removed}
                audit_api_key_change(actor, key.name, key.short_token, "updated", details)
                continue
        audit_api_key_change(actor, key.name, key.short_token, "revoked")
        revoked.append(key.name)
    return revoked


def clear_earlier_org(
    *, actor: str, group_store: GroupStore, key_store: APIKeyStore | None, org: str
) -> None:
    """Remove what an earlier org named *org* left: its two groups, then the keys naming them.

    Whatever makes an org calls this before it writes the record. The groups go first, so no key can be minted naming them while the keys are swept.

    Args:
        actor: Who the audit events name.
        group_store: Where the groups are.
        key_store: Where the keys are, or None where there are none.
        org: The org's name.

    Raises:
        RoleGroupsLeftError: Some of it may still be there.
    """
    drop_org_role_groups(group_store=group_store, org=org)
    if key_store is None:
        return
    try:
        revoke_org_keys(actor=actor, group_store=group_store, key_store=key_store, org=org)
    except Exception as exc:  # whatever stops it, a key may still name them
        raise RoleGroupsLeftError(f"API keys of org '{org}' not removed") from exc
