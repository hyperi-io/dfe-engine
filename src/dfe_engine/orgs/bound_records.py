#  Project:      dfe-engine
#  File:         orgs/bound_records.py
#  Purpose:      Remove what is bound to an org by its name
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""What is bound to an org by its name: role groups, API keys, accounts, sign-in providers, ingest credentials and packs.

An org's name is all these records hold of it, so a later org of the name would take them. Whatever makes or deletes an org removes them here.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.accounts import delete_link_records
from dfe_engine.auth.audit import (
    audit_account_change,
    audit_api_key_change,
    audit_resource_change,
)
from dfe_engine.auth.identity_links import unlink_provider
from dfe_engine.auth.membership import forget_account
from dfe_engine.auth.oidc.credential_env import delete_stored_secrets
from dfe_engine.delete_marks import ClearSaved, SavedObjectsLeftError, clear_saved_scopes
from dfe_engine.feeds.orgs import remove_org_from_feeds
from dfe_engine.governance.ch.models import group_secret_path, org_secret_path
from dfe_engine.orgs.registry import UnreadableOrgError, may_name
from dfe_engine.orgs.role_groups import (
    OrgRecordsLeftError,
    check_org_role_groups,
    drop_org_role_groups,
    org_role_groups,
    stored_group,
)
from dfe_engine.orgs.tenant_scope import org_tenant_ids
from dfe_engine.packs.orgs import remove_org_from_packs
from dfe_engine.packs.record import damaged_records

if TYPE_CHECKING:
    from dfe_engine.auth.accounts import AccountStore
    from dfe_engine.auth.api_keys import APIKeyStore
    from dfe_engine.auth.attributes import AttributeStore
    from dfe_engine.auth.groups import GroupStore
    from dfe_engine.auth.oidc.registry import OIDCProviderRegistry
    from dfe_engine.gitcrud import GitCrud
    from dfe_engine.orgs.registry import OrgRegistry


_CREDENTIAL = "ingest credential"
# Where a credential file names orgs, bar a relay's ``writes``.
_CREDENTIAL_FIELDS = ("org", "orgs", "default_org")


class DamagedRecordFileError(OrgRecordsLeftError):
    """Record files that do not load may name the org, so what they hold can't be told."""

    def __init__(self, files: list[tuple[str, Path]]) -> None:
        kinds: dict[str, list[str]] = {}
        for kind, path in files:
            kinds.setdefault(kind, []).append(f"'{path.name}'")
        super().__init__(
            " and ".join(
                f"{kind} file {', '.join(names)} does not load" for kind, names in kinds.items()
            )
        )


@dataclass(frozen=True, slots=True)
class OrgStores:
    """The stores holding records bound to an org by name. One that is None holds none.

    Attributes:
        groups: Role groups.
        keys: API keys.
        accounts: Accounts.
        providers: Sign-in providers.
        secrets: Where the providers' secrets and the ClickHouse passwords are stored.
        registry: The org registry, which holds the ingest credentials.
        clear_saved: Clears saved objects.
        deploy_repo: The deploy repo, which holds the packs' install records.
        group_attributes: The groups' sensitive attributes.
        account_attributes: The accounts' sensitive attributes.
    """

    groups: GroupStore
    keys: APIKeyStore | None = None
    accounts: AccountStore | None = None
    providers: OIDCProviderRegistry | None = None
    secrets: Any | None = None
    registry: OrgRegistry | None = None
    clear_saved: ClearSaved | None = None
    deploy_repo: GitCrud | None = None
    group_attributes: AttributeStore | None = None
    account_attributes: AttributeStore | None = None


def take_gone_orgs_off_packs(
    *, actor: str, crud: GitCrud, registry: OrgRegistry, held: Mapping[str, str | None]
) -> list[str]:
    """Take each org of *held*, by name and creation time, off the packs where it has since gone.

    A write that puts an org on a pack calls this once it is stored, since a delete may have swept the packs before.

    Returns:
        The names taken off.
    """
    gone = []
    for name, created_at in held.items():
        try:
            org = registry.get(name)
        except UnreadableOrgError:
            continue  # an unreadable org is still there
        if org is None or org.created_at != created_at:
            remove_org_from_packs(actor=actor, crud=crud, org=name)
            gone.append(name)
    return gone


def key_identifiers(*, group_store: GroupStore, org: str) -> set[str]:
    """What a key can name *org*'s two groups by: each name, and the provider id of one that is the org's own.

    A same-named group tied to another org or none is left to its keys. So is one whose file does not load, since whose it is can't be told, and the create of an org under this name takes them off first.
    """
    found: set[str] = set()
    for name in org_role_groups(org=org):
        try:
            group = stored_group(group_store=group_store, name=name)
        except ValueError as exc:
            logger.warning(
                "API keys keep a group whose file does not load", group=name, error=str(exc)
            )
            continue
        if group is None:
            found.add(name)
        elif group.scope_org == org:
            found.add(name)
            if group.source_id:
                found.add(group.source_id)
    return found


def _accounts_of(account_store: Any, org: str) -> list[Any]:
    """The accounts that go with *org*. A file that does not load is passed over: the routes judge it."""
    return [
        account
        for account in account_store.scan(skip_unreadable=True)
        if account.org == org and not account.is_link_record and not account.is_soft_deleted
    ]


def refuse_protected_accounts(stores: OrgStores, org: str) -> None:
    """Raise ``ProtectedAccountError`` where a recovery account is bound to *org*."""
    if stores.accounts is not None:
        for account in _accounts_of(stores.accounts, org):
            stores.accounts.protected.check_account_delete(account.username)


def damaged_files(stores: OrgStores) -> list[tuple[str, Path]]:
    """Each stored record file that does not load, with the kind of record it holds."""
    found: list[tuple[str, Path]] = []
    if stores.keys is not None:
        found += [("API key", path) for path in stores.keys.damaged()]
    if stores.providers is not None:
        found += [("sign-in provider", path) for path in stores.providers.damaged()]
    if stores.accounts is not None:
        found += [("account", path) for path in stores.accounts.damaged_files()]
    if stores.registry is not None:
        found += [(_CREDENTIAL, path) for path in stores.registry.ingest_credentials.damaged()]
    if stores.deploy_repo is not None:
        found += [("pack record", path) for path in damaged_records(stores.deploy_repo)]
    return found


def damaged_files_naming(
    *, identifiers: set[str], stores: OrgStores, org: str
) -> list[tuple[str, Path]]:
    """The record files that do not load and may name *org* or one of its groups."""
    words = {org, *org_role_groups(org=org), *identifiers}
    return [
        (kind, path)
        for kind, path in damaged_files(stores)
        if may_name(path, words, _CREDENTIAL_FIELDS if kind == _CREDENTIAL else ())
    ]


def revoke_org_keys(
    *, actor: str, identifiers: set[str], key_store: APIKeyStore, org: str
) -> list[str]:
    """Revoke every API key bound to *org* and take *identifiers* off every other key.

    A key that named no other group is revoked. A file that does not load is passed over.

    Args:
        actor: Who the audit events name.
        identifiers: The group names and provider ids to take off (:func:`key_identifiers`).
        key_store: Where the keys are.
        org: The org's name.

    Returns:
        The names of the keys revoked.
    """
    revoked = []
    for key in key_store.readable():
        if key.org == org:
            try:
                key_store.revoke(key.short_token)
            except KeyError:
                continue  # revoked since it was listed
        else:
            removed, kept = key_store.remove_groups(key.name, identifiers)
            if not removed:
                continue
            if kept:
                details = {"groups": kept, "removed": removed}
                audit_api_key_change(actor, key.name, key.short_token, "updated", details)
                continue
        audit_api_key_change(actor, key.name, key.short_token, "revoked")
        revoked.append(key.name)
    return revoked


def remove_org_accounts(
    *,
    account_store: AccountStore,
    actor: str,
    attributes: AttributeStore | None = None,
    group_store: GroupStore,
    org: str,
) -> list[str]:
    """Delete every account bound to *org*, as a single account delete does.

    Returns:
        The names of the accounts deleted.
    """
    doomed = _accounts_of(account_store, org)
    for account in doomed:
        account_store.delete(
            account.username,
            around_unlink=partial(
                forget_account, group_store, account.username, attributes=attributes
            ),
        )
        delete_link_records(account_store, account)
        audit_account_change(actor, account.username, "deleted")
    return [account.username for account in doomed]


def remove_org_providers(
    *,
    account_store: AccountStore,
    actor: str,
    org: str,
    providers: OIDCProviderRegistry,
    removed: list[str],
    secrets: Any | None,
) -> None:
    """Delete every sign-in provider bound to *org*, with its stored secrets.

    Args:
        account_store: Where the sign-ins linked through a provider are.
        actor: Who the audit events name.
        org: The org's name.
        providers: Where the providers are.
        removed: Each name is added as its provider goes, so a failure part way leaves the caller knowing which.
        secrets: Where the providers' secrets are stored.
    """
    bound = [(name, provider) for name, provider in providers.list() if provider.org == org]
    for name, provider in bound:
        unlink_provider(org=org, provider=name, store=account_store, skip_unreadable=True)
        providers.delete(name)
        removed.append(name)
        delete_stored_secrets(provider=provider, store=secrets)
        audit_resource_change(actor, "oidc_provider", name, "deleted")


def _forget_passwords(*, org: str, required: bool, stores: OrgStores) -> bool:
    """Delete the stored ClickHouse passwords of *org* and its two groups, so a later org of the name gets its own.

    With *required* False one that will not go is logged, and the answer is False.
    """
    gone_all = True
    if stores.secrets is None:
        return gone_all
    # A same-named group tied elsewhere is still there, and keeps its password.
    gone = [name for name in org_role_groups(org=org) if not stores.groups.holds(name)]
    for path in [org_secret_path(org), *map(group_secret_path, gone)]:
        try:
            stores.secrets.delete(path)
        except Exception as exc:
            if required:
                raise
            logger.warning(
                "ClickHouse password not deleted, so the next reconcile deletes it",
                org=org,
                path=path,
                error=str(exc),
            )
            gone_all = False
    return gone_all


def _drop_group_attributes(*, org: str, stores: OrgStores) -> None:
    """Delete the sensitive attributes of *org*'s two groups, leaving those of one still there."""
    if stores.group_attributes is None:
        return
    for name in org_role_groups(org=org):
        if not stores.groups.holds(name):
            stores.group_attributes.delete(name)


def clear_earlier_org(
    *,
    actor: str,
    org: str,
    passwords_required: bool = True,
    removed_providers: list[str] | None = None,
    stores: OrgStores,
) -> bool:
    """Remove what is bound to *org*: its ingest tokens, its two groups, then its keys, packs, rule groups, providers and accounts.

    Whatever makes an org calls this before it writes the record, and a delete again once the record has gone. The groups go first, so no key can be minted naming them while the keys are swept.

    Args:
        actor: Who the audit events name.
        org: The org's name.
        passwords_required: False for a delete, whose ClickHouse passwords the reconcile also deletes.
        removed_providers: Collects the sign-in providers deleted, for the caller to stop serving.
        stores: Where the records are.

    Returns:
        False where *passwords_required* is False and a ClickHouse password is still stored.

    Raises:
        OrgRecordsLeftError: Some of it may still be there.
    """
    removed = removed_providers if removed_providers is not None else []
    try:
        # Read before the groups go, since only they hold their provider ids.
        identifiers = key_identifiers(group_store=stores.groups, org=org)
        if named := damaged_files_naming(identifiers=identifiers, stores=stores, org=org):
            raise DamagedRecordFileError(named)
        check_org_role_groups(group_store=stores.groups, org=org)
        if stores.registry is not None:
            for credential in stores.registry.remove_left_credentials(org):
                audit_resource_change(actor, "ingest_credential", credential, "deleted")
        drop_org_role_groups(group_store=stores.groups, org=org)
        _drop_group_attributes(org=org, stores=stores)
        passwords_gone = _forget_passwords(org=org, required=passwords_required, stores=stores)
        if stores.keys is not None:
            revoke_org_keys(actor=actor, identifiers=identifiers, key_store=stores.keys, org=org)
        if stores.deploy_repo is not None:
            remove_org_from_packs(actor=actor, crud=stores.deploy_repo, org=org)
            remove_org_from_feeds(actor=actor, crud=stores.deploy_repo, org=org)
        if stores.accounts is None:
            return passwords_gone
        if stores.providers is not None:
            remove_org_providers(
                account_store=stores.accounts,
                actor=actor,
                org=org,
                providers=stores.providers,
                removed=removed,
                secrets=stores.secrets,
            )
        remove_org_accounts(
            account_store=stores.accounts,
            actor=actor,
            attributes=stores.account_attributes,
            group_store=stores.groups,
            org=org,
        )
    except OrgRecordsLeftError:
        raise
    except Exception as exc:  # whatever stops it, something may still be bound to the name
        raise OrgRecordsLeftError(f"Records bound to org '{org}' not removed") from exc
    return passwords_gone


def clear_org_objects(*, org: str, stores: OrgStores, tenant_ids: list[str]) -> None:
    """Clear the saved objects of *org*'s name and *tenant_ids*, and of its two groups.

    A scope an org or a group still there holds is left, so a live org keeps all but the ids it dropped.

    Raises:
        SavedObjectsLeftError: Some are still stored, or an org file does not load.
    """
    held: set[str] = set()
    if stores.registry is not None:
        others, unreadable = stores.registry.snapshot()
        if unreadable:  # whose ids are whose can't be told
            raise SavedObjectsLeftError(f"org '{org}'")
        for other in others:
            held |= {other.name, *org_tenant_ids(other)}
    gone = [name for name in org_role_groups(org=org) if not stores.groups.holds(name)]
    scopes = [("org", marker) for marker in dict.fromkeys([org, *tenant_ids]) if marker not in held]
    scopes += [("group", name) for name in gone]
    clear_saved_scopes(clear=stores.clear_saved, scopes=scopes, what=f"org '{org}'")
    for name in gone:
        stores.groups.forget_delete(name)


def finish_org_delete(
    *, actor: str, org: str, removed_providers: list[str] | None = None, stores: OrgStores
) -> None:
    """Finish the mark of *org*: what is bound to it, then its saved objects, then the mark.

    A mark beside the org's record is of an id an update dropped, or of a delete that never removed the org, so nothing bound to the org goes.

    Raises:
        OrgRecordsLeftError: Records bound to the org may still be there.
        SavedObjectsLeftError: Its saved objects are still stored.
    """
    registry = stores.registry
    if registry is None:
        return
    with registry.deletes.held(org) as tenant_ids:
        if tenant_ids is None:
            return
        passwords_gone = True
        if not registry.holds(org):
            passwords_gone = clear_earlier_org(
                actor=actor,
                org=org,
                passwords_required=False,
                removed_providers=removed_providers,
                stores=stores,
            )
        clear_org_objects(org=org, stores=stores, tenant_ids=tenant_ids)
        if not passwords_gone:
            raise OrgRecordsLeftError(f"A ClickHouse password of org '{org}' is not deleted")
        registry.deletes.remove(org)


def finish_claimed_deletes(
    *,
    actor: str,
    markers: set[str],
    removed_providers: list[str] | None = None,
    stores: OrgStores,
) -> None:
    """Finish each marked delete or dropped id of an org that held one of *markers*, as its name or a tenant id.

    Whatever gives an org a name or a tenant id calls this first, so it never takes what an
    earlier holder left.

    Raises:
        OrgRecordsLeftError: Records bound to one may still be there.
        SavedObjectsLeftError: The saved objects of one are still stored.
    """
    registry = stores.registry
    if registry is None:
        return
    for org in registry.deletes.claimed(markers):
        finish_org_delete(actor=actor, org=org, removed_providers=removed_providers, stores=stores)
