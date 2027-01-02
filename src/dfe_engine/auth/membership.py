#  Project:      dfe-engine
#  File:         auth/membership.py
#  Purpose:      Keep Account.groups in sync with Group.members
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Which groups an account holds, and keeping ``Account.groups`` and ``Group.members`` in step."""

from collections.abc import Collection, Generator, Iterable, Mapping
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.auth.accounts import Account, AccountFileError, AccountStore, LinkedIdentity
from dfe_engine.auth.api_keys import APIKeyStore
from dfe_engine.auth.audit import audit_api_key_change
from dfe_engine.auth.groups import Group, GroupStore

if TYPE_CHECKING:
    from dfe_engine.auth.attributes import AttributeStore


def linked_providers(names: Iterable[str], bindings: Mapping[str, str]) -> frozenset[str]:
    """The provider names *names* answer for: each one, and each that a binding joins to it.

    ``auth.source_provider_bindings`` declares a SCIM stamp and an OIDC provider one
    identity source, so a group either of them linked is linked for both.

    Args:
        names: Provider names or source stamps, empties ignored.
        bindings: ``auth.source_provider_bindings``, stamp to OIDC provider name.

    Returns:
        The names, plus every stamp bound to one of them and every provider one is bound to.
    """
    own = {name for name in names if name}
    related = {target for stamp, target in bindings.items() if stamp in own}
    related |= {stamp for stamp, target in bindings.items() if target in own}
    return frozenset(name for name in own | related if name)


def _assertions(
    *, asserted: Iterable[str], identities: Iterable[LinkedIdentity], stamp: str
) -> list[tuple[str, Iterable[str]]]:
    """Each (provider, identifiers) an account's IdPs assert: its own list under its stamp, then each linked sign-in's."""
    assertions = [(stamp, asserted)] if stamp else []
    assertions.extend((identity.provider, identity.groups) for identity in identities)
    return assertions


def linked_groups(
    identifiers: Iterable[str], groups: Iterable[Group], providers: Collection[str]
) -> list[Group]:
    """The stored groups an identity provider's asserted *identifiers* are linked to.

    A group is linked when its ``source_id`` is the identifier and its
    ``source_provider`` is one of *providers*. A group naming no provider links for
    none, since otherwise every provider asserting the id would take it. Its name never
    links: a directory user can pick a group's display name, but not the id the
    directory assigns it. The OIDC group sync links by the same rule.

    Args:
        identifiers: What the IdP asserted: group ids, or names where it sends names.
        groups: Every stored group, listed once by the caller.
        providers: The providers the assertion answers for (:func:`linked_providers`).

    Returns:
        The linked groups, in stored order.
    """
    wanted = set(identifiers)
    return [
        group
        for group in groups
        if group.source_id
        and group.source_id in wanted
        and group.source_provider
        and group.source_provider in providers
    ]


def groups_held(
    account: Account, groups: Iterable[Group], *, bindings: Mapping[str, str]
) -> list[str]:
    """The names of the groups *account* holds, which its roles resolve from (never a token).

    The group files are the authority, so a member removed there loses the group even
    while the account's own list still names it. An IdP-owned account's own list is
    what its IdP asserts, and holds only the groups those identifiers are linked to
    (:func:`linked_groups`), beside any an operator added it to by hand. Each IdP
    sign-in linked to the account adds the groups its own assertion links to.

    Args:
        account: The account.
        groups: Every stored group, listed once by the caller.
        bindings: ``auth.source_provider_bindings``.

    Returns:
        Sorted group names.
    """
    held = groups_held_by(
        account.username,
        account.groups,
        account.source_provider,
        groups,
        bindings=bindings,
        identities=account.identities,
    )
    return [group.name for group in held]


def groups_held_by(
    username: str,
    asserted: Iterable[str],
    stamp: str,
    groups: Iterable[Group],
    *,
    bindings: Mapping[str, str],
    identities: Iterable[LinkedIdentity] = (),
) -> list[Group]:
    """The stored groups an account with these fields holds, the lookup :func:`groups_held` makes.

    The JIT sign-in check calls this with the fields the account will carry, so a
    login is admitted exactly when the account would hold a role.

    Args:
        username: The account's name, which group member lists name.
        asserted: The identifiers its IdP asserts, its own ``groups`` list.
        stamp: Its ``source_provider``. Empty for a local account, which holds no
            linked group.
        groups: Every stored group, listed once by the caller.
        bindings: ``auth.source_provider_bindings``.
        identities: The IdP sign-ins linked to the account, each linking groups by
            its own assertion under its own provider.

    Returns:
        The held groups, sorted by name.
    """
    listed = list(groups)
    held = {group.name: group for group in listed if username in group.members}
    for provider, identifiers in _assertions(asserted=asserted, identities=identities, stamp=stamp):
        providers = linked_providers([provider], bindings)
        held.update((group.name, group) for group in linked_groups(identifiers, listed, providers))
    return [held[name] for name in sorted(held)]


def groups_held_by_link(
    account: Account, groups: Iterable[Group], *, bindings: Mapping[str, str]
) -> dict[str, str]:
    """Each group *account* holds only through an IdP assertion, by name, with the provider whose assertion links it. A group it is also a stored member of is left out."""
    listed = list(groups)
    members = {group.name for group in listed if account.username in group.members}
    held = {}
    assertions = _assertions(
        asserted=account.groups, identities=account.identities, stamp=account.source_provider
    )
    for provider, identifiers in assertions:
        providers = linked_providers([provider], bindings)
        for group in linked_groups(identifiers, listed, providers):
            if group.name not in members:
                held.setdefault(group.name, provider)
    return dict(sorted(held.items()))


def groups_held_after(
    *,
    account: Account,
    added: Iterable[str],
    bindings: Mapping[str, str],
    groups: Iterable[Group],
    removed: Iterable[str],
) -> list[str]:
    """Return the names of the groups *account* holds once a write gives it its groups list and the group files catch up.

    *account* already carries the list the write gives it; *added* and *removed* are the group names :func:`sync_group_members_for_account_groups_change` then lists it in or takes it out of. An IdP-owned account's list is also its assertion, so a write can change what it holds by link as well as by membership.
    """
    gained = set(added)
    lost = set(removed)
    rewritten = []
    for group in groups:
        members = [
            member
            for member in group.members
            if (member != account.username) or (group.name not in lost)
        ]
        if group.name in gained and account.username not in members:
            members.append(account.username)
        rewritten.append(group.model_copy(update={"members": members}))
    return groups_held(account=account, bindings=bindings, groups=rewritten)


def groups_named(identifiers: Iterable[str], groups: Iterable[Group]) -> list[Group]:
    """The stored groups *identifiers* name, each by group name else by provider source_id.

    The lookup role resolution makes, so these are the groups whose roles those
    identifiers carry. An identifier that names no group is left out.

    Args:
        identifiers: Group names or IdP-asserted provider ids.
        groups: Every stored group, listed once by the caller.

    Returns:
        The named groups, each once, in the order first named.
    """
    listed = list(groups)
    by_name = {group.name: group for group in listed}
    by_source_id = {group.source_id: group for group in listed if group.source_id}
    named: dict[str, Group] = {}
    for identifier in identifiers:
        group = by_name.get(identifier) or by_source_id.get(identifier)
        if group is not None:
            named.setdefault(group.name, group)
    return list(named.values())


@contextmanager
def forget_account(
    group_store: GroupStore, username: str, *, attributes: AttributeStore | None = None
) -> Generator[None]:
    """Remove *username* from every group that lists it, and its sensitive *attributes*.

    Both are keyed by name, so without this an account recreated under the name would
    inherit them. Pass it as the ``around_unlink`` of the account's delete: both are put
    back when the block fails with the account still stored.
    """
    listed = [group.name for group in group_store.list() if username in group.members]
    with nullcontext() if attributes is None else attributes.removing(username):
        try:
            sync_group_members_for_account_groups_change(group_store, username, removed=listed)
            yield
        except KeyError:  # another engine deleted the account first
            raise
        except Exception:
            sync_group_members_for_account_groups_change(group_store, username, added=listed)
            raise


def delete_group_with_members(
    group_store: GroupStore,
    account_store: AccountStore,
    group_name: str,
    members: Collection[str],
    *,
    attributes: AttributeStore,
) -> None:
    """Delete a group, its sensitive *attributes* and its name on the *members*' accounts.

    A rejected delete leaves all three as they were.

    Raises:
        KeyError: If the group does not exist.
        GroupHasMembersError: If the group has a member not in *members*.
        MarkNotStoredError: If the disk refused the delete's mark.
        SavedObjectsLeftError: If the mark already there can't be read.
    """
    detached: list[str] = []

    def detach() -> None:
        for member in members:
            account = _member_account(account_store, member)
            if account is not None and group_name in account.groups:
                detached.append(member)
        sync_account_groups_for_membership_change(account_store, group_name, removed=detached)

    with attributes.removing(group_name, held=lambda: group_store.holds(group_name)):
        try:
            group_store.delete(group_name, members=members, before_unlink=detach)
        except Exception:
            if group_store.holds(group_name):
                sync_account_groups_for_membership_change(account_store, group_name, added=detached)
            raise


def drop_group_from_keys(*, actor: str, group: Group, key_store: APIKeyStore) -> None:
    """Take the deleted *group* off every API key naming it, so no later group of the name gives a key its roles.

    A key left with no group is revoked. Each change is audited as *actor*'s. A key that
    can't be written is logged and keeps the name.
    """
    identifiers = {group.name, group.source_id} - {""}
    for key in key_store.readable():
        try:
            removed, kept = key_store.remove_groups(key.name, identifiers)
        except OSError as exc:
            logger.error(
                "An API key still names a deleted group, so revoke the key",
                key=key.name,
                group=group.name,
                error=str(exc),
            )
            continue
        if removed and kept:
            details = {"groups": kept, "removed": removed}
            audit_api_key_change(actor, key.name, key.short_token, "updated", details)
        elif removed:
            audit_api_key_change(actor, key.name, key.short_token, "revoked")


def _member_account(account_store: AccountStore, username: str) -> Account | None:
    """*username*'s account, or None where there is none or its file doesn't load.

    ``Group.members`` decides who holds a group, so the change counts for a damaged account too.
    """
    try:
        return account_store.get(username)
    except AccountFileError as exc:
        logger.warning("Left the groups on an account that does not load", error=str(exc))
        return None


def sync_account_groups_for_membership_change(
    account_store: AccountStore,
    group_name: str,
    *,
    added: Iterable[str] = (),
    removed: Iterable[str] = (),
) -> None:
    """Update ``Account.groups`` after ``Group.members`` changes.

    Only local accounts that exist are updated. An IdP-owned account (``source_provider`` set) is never written: its list is what its IdP asserts (:func:`groups_held_by`), so a group name written there would be read as an assertion and could link it to another group whose source ID it is. Its membership is read from ``Group.members`` instead. Unknown usernames are skipped.
    """
    for username in added:
        account = _member_account(account_store, username)
        if (account is None) or (account.source_provider) or (group_name in account.groups):
            continue
        account_store.update(username, groups=[*account.groups, group_name])

    for username in removed:
        account = _member_account(account_store, username)
        if (account is None) or (account.source_provider) or (group_name not in account.groups):
            continue
        account_store.update(
            username,
            groups=[g for g in account.groups if g != group_name],
        )


def sync_group_members_for_account_groups_change(
    group_store: GroupStore,
    username: str,
    *,
    added: Iterable[str] = (),
    removed: Iterable[str] = (),
) -> None:
    """Update ``Group.members`` after ``Account.groups`` changes.

    Unknown groups are skipped (no error).
    """
    for group_name in added:
        try:
            group_store.add_member(group_name, username)
        except KeyError:
            continue

    for group_name in removed:
        try:
            group_store.remove_member(group_name, username)
        except KeyError:
            continue
