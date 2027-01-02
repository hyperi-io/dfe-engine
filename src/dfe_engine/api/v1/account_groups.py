#  Project:      dfe-engine
#  File:         api/v1/account_groups.py
#  Purpose:      Group CRUD REST endpoints (scope-aware)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Group management router -- CRUD for RBAC groups.

POST   /api/v1/auth/groups                           -> Create group
GET    /api/v1/auth/groups                           -> List groups
GET    /api/v1/auth/groups/{name}                    -> Get group detail
PUT    /api/v1/auth/groups/{name}                    -> Update group
POST   /api/v1/auth/groups/{name}/members            -> Add member
DELETE /api/v1/auth/groups/{name}/members/{username}  -> Remove member
DELETE /api/v1/auth/groups/{name}                    -> Delete group

A group made here is system-wide. Only each org's admin and viewer pair, which the org registry makes, is scoped to an org. Checks run at the group's scope, and a caller sees a group it may read at that scope plus every group it belongs to, so an org's pair is never listed outside that org.

A group's ``source_id`` and ``source_provider`` link it to an IdP group: a login asserting that id takes the group's roles, so setting or moving the link needs the role rights adding a member does. No two groups may carry one id, and no group's name may be another group's id either, since an API key resolves a group identifier by name first, then by id. A provider id therefore names one group across every org, so setting or changing a link needs group:write system-wide.

A group the caller cannot see answers every route as a missing one, and a caller that cannot see every group is told only that a name is not available, so no answer says a group outside its scope exists.

A group's ``ch_tier`` sets the limits and quota of its ClickHouse user, and its ``org_ids`` the orgs a scoped role of a system-wide group reaches, so setting or changing either needs system:write system-wide.

A membership change is mirrored onto a local account's ``groups`` list, never onto an IdP-owned account's, which holds what its IdP asserts.
"""

import functools
import unicodedata
from collections.abc import Iterable
from typing import Annotated, Any, NamedTuple

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from scalo.api import (
    FieldError,
    ListQuery,
    Page,
    ProblemError,
    filter_by_search,
    list_query,
    paginate,
    sort_by_order,
)
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    ReauthGrant,
    bound_account,
    bound_org,
    check_action,
    check_platform_action,
    clear_deleted_group,
    groups_granting,
    is_action_allowed,
    live_role_config,
    provider_bindings,
    reads_every_org,
    refuse_without_grant,
    registered_orgs,
    require_action,
    require_group_reauth,
    require_platform_action,
    unreadable_orgs,
)
from dfe_engine.auth import AuthorizationError, RoleConfig, Scope
from dfe_engine.auth.accounts import AccountStore
from dfe_engine.auth.audit import audit_group_change, audit_permission_denied
from dfe_engine.auth.groups import (
    Group,
    GroupExistsError,
    GroupHasMembersError,
    GroupStore,
    identifier_holder,
    source_id_holder,
)
from dfe_engine.auth.membership import (
    delete_group_with_members,
    drop_group_from_keys,
    groups_held_by,
)
from dfe_engine.auth.models import ORG_ADMIN_ROLE, ungrantable_roles
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.auth.reauth import grant_target
from dfe_engine.auth.scim_mapping import SCIM_SOURCE_PROVIDER
from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.governance.ch import request_ch_rbac_reconcile
from dfe_engine.governance.ch.models import default_tiers
from dfe_engine.names import StoreName
from dfe_engine.orgs.models import TenantId
from dfe_engine.orgs.registry import UnreadableOrgError
from dfe_engine.orgs.role_groups import is_org_role_group, org_role_breach
from dfe_engine.orgs.tenant_scope import resolve_orgs

router = APIRouter(prefix="/groups", tags=["Groups"])

_LINK_FIELD_MAX_LENGTH = 512
_DESCRIPTION_MAX_LENGTH = 512
_CH_TIER_MAX_LENGTH = 128

_CH_TIER_DESCRIPTION = (
    "The ClickHouse tier the group's user holds, by its name in the dfe-schemas catalogue, such "
    "as analyst_tier_3. Empty for the default analyst tier. A group whose roles hold "
    "query:direct takes a read-only tier. Setting or changing it needs system:write system-wide."
)

_ORG_IDS_DESCRIPTION = (
    "The orgs the group names, each by its name or one of its tenant ids. On a system-wide group, "
    "org_viewer and a scoped role reach these orgs alone, and any other role reaches every org. "
    "A group holding only such roles gets a ClickHouse user when these name exactly one org. "
    "Setting or changing them needs system:write system-wide."
)

_SOURCE_ID_DESCRIPTION = (
    "The group identifier the identity provider asserts in its tokens: the group name for "
    "Okta, dex and Keycloak groups claims, the object ID for Entra. A login through "
    "source_provider asserting it takes this group's roles. Empty for a group managed only "
    "here. A non-empty source ID needs a source_provider. At most 512 characters, with no "
    "control characters and no leading or trailing whitespace; no other group may carry it."
)
_SOURCE_PROVIDER_DESCRIPTION = (
    "The provider whose logins the source ID answers, required with a source ID: an OIDC "
    "provider name, a key or value of auth.source_provider_bindings, 'scim' or, while "
    "auth.trust_proxy_auth_headers is on, auth.proxy_provider. At most 512 characters."
)


# -- Request / Response models --------------------------------


class CreateGroupRequest(BaseModel):
    """Body for creating a system-wide group."""

    # A body naming a scope is refused rather than stored system-wide, which would widen what it grants.
    model_config = ConfigDict(extra="forbid")

    name: StoreName = Field(description="Unique group name")
    roles: list[str] = Field(description="Roles assigned to all group members")
    description: str = Field(
        default="", description="Human-readable description", max_length=_DESCRIPTION_MAX_LENGTH
    )
    members: list[str] = Field(
        default_factory=list,
        description="Account usernames in this group (local login resolves roles from this list)",
    )
    source_id: str = Field("", description=_SOURCE_ID_DESCRIPTION)
    source_provider: str = Field("", description=_SOURCE_PROVIDER_DESCRIPTION)
    ch_tier: str = Field("", description=_CH_TIER_DESCRIPTION, max_length=_CH_TIER_MAX_LENGTH)
    org_ids: list[TenantId] = Field(default_factory=list, description=_ORG_IDS_DESCRIPTION)


class UpdateGroupRequest(BaseModel):
    """Body for updating a group, where an omitted field keeps its value."""

    roles: list[str] | None = Field(None, description="Replace role list")
    description: str | None = Field(
        default=None, description="Replace description", max_length=_DESCRIPTION_MAX_LENGTH
    )
    members: list[str] | None = Field(None, description="Replace member username list")
    source_id: str | None = Field(
        None, description=f"Replace the source ID; omit to keep it. {_SOURCE_ID_DESCRIPTION}"
    )
    source_provider: str | None = Field(
        None,
        description=f"Replace the source provider; omit to keep it. {_SOURCE_PROVIDER_DESCRIPTION}",
    )
    ch_tier: str | None = Field(
        None,
        description=f"Replace the ClickHouse tier; omit to keep it. {_CH_TIER_DESCRIPTION}",
        max_length=_CH_TIER_MAX_LENGTH,
    )
    org_ids: list[TenantId] | None = Field(
        None, description=f"Replace the orgs; omit to keep them. {_ORG_IDS_DESCRIPTION}"
    )


class AddMemberRequest(BaseModel):
    """Body for adding one account to a group."""

    username: str = Field(description="Account username to add")


class GroupResponse(BaseModel):
    """A group as the API returns it."""

    name: str
    description: str
    roles: list[str]
    members: list[str]
    linked_members: list[str] = Field(
        default_factory=list,
        description="Accounts that hold the group through an IdP sign-in its link matches, "
        "beside the stored members. Read-only: writing members never sets them.",
    )
    scope: str
    source_id: str
    source_provider: str
    ch_tier: str = Field(description="Empty for the default analyst tier")
    org_ids: list[str] = Field(description="The orgs the group names, by name or tenant id")


class AttributesRequest(BaseModel):
    """Full-replace body for a group's attribute blob (non-sensitive or sensitive)."""

    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("attributes")
    @classmethod
    def _bounded_depth(cls, value: dict[str, Any]) -> dict[str, Any]:
        from dfe_engine.auth.attributes import check_attribute_depth

        return check_attribute_depth(value)


# -- Helpers --------------------------------------------------


def scope_of(group: Group) -> Scope:
    """The scope *group*'s roles bind at: its owning org's, else system-wide."""
    org = group.scope_org
    return Scope(type="org", id=org) if org else Scope()


def _member_name(request: Request, user) -> str | None:
    """The username the session's own account is listed under in group members, if any."""
    account = bound_account(request, user.user_id)
    return account.username if account is not None else None


def _held(request: Request, user) -> set[str]:
    """The names of the groups the session's roles come from, resolved as its roles were.

    An identifier that names one group and is another's provider id holds the first alone.
    """
    return set(groups_granting(user.groups, request.app.state.group_store))


def _visible(request: Request, user, group: Group, member: str | None, held: set[str]) -> bool:
    """Whether the session sees *group*: always its own, else by group:read at the group's scope.

    Org-local groups stay invisible outside their org. A member is listed in the group
    file, or holds the group through its session's groups (*held*): an identity provider
    asserts those, and an API key carries its own.
    """
    if member is not None and member in group.members:
        return True
    if group.name in held:
        return True
    return is_action_allowed(request, user, scopes_dict["group_read"], scope=scope_of(group))


def visible_groups(request: Request, user, groups: Iterable[Group]) -> list[Group]:
    """The *groups* the session sees (:func:`_visible`), in their order."""
    member = _member_name(request, user)
    held = _held(request, user)
    return [group for group in groups if _visible(request, user, group, member, held)]


def _not_found(name: str) -> ProblemError:
    return ProblemError(404, f"Group '{name}' not found", code="not_found")


def _visible_group(request: Request, user, name: str) -> Group:
    """The stored group *name* when the session sees it (:func:`_visible`).

    Raises:
        ProblemError: The 404 a missing group answers, for one outside the caller's scope too.
    """
    group = request.app.state.group_store.get(name)
    if group is None or not visible_groups(request, user, [group]):
        raise _not_found(name)
    return group


def _refuse_org_role_group_change(*, group: Group) -> None:
    """Refuse 409 ``org_role_group`` on a change to an org's admin or viewer group, which changes only with the org and its accounts' roles."""
    if is_org_role_group(group=group):
        raise ProblemError(
            409,
            f"Group {group.name!r} belongs to org {group.scope_org!r}: it changes only with "
            "the org and its accounts' roles",
            code="org_role_group",
        )


def _refuse_org_admin_at_system_scope(*, name: str, roles: Iterable[str], scope: str) -> None:
    """Refuse 422 ``org_admin_org_only`` when the system group *name* would grant ``org_admin``, which binds only at an org's scope."""
    if (ORG_ADMIN_ROLE in roles) and (not (scope.startswith("org:"))):
        raise ProblemError(
            422,
            f"Role {ORG_ADMIN_ROLE!r} is bound only at an org's scope, so system group "
            f"{name!r} may not grant it",
            code="org_admin_org_only",
        )


def _refuse_link_below_system_scope(request: Request, user) -> None:
    """Refuse a link change from a caller without group:write system-wide.

    A provider id names one group across every org, so an org-scoped writer that could
    set one could take an id a system group needs, and read in a refusal whether
    another org already holds it.

    Raises:
        AuthorizationError: 403 before any other group is looked at.
    """
    if reads_every_org(request, user, scopes_dict["group_write"]):
        return
    reason = (
        "linking a group to an identity provider needs group:write system-wide, "
        "since a provider id names one group across every org"
    )
    audit_permission_denied(user.user_id, scopes_dict["group_write"], user.roles, reason)
    raise AuthorizationError(reason)


def _response(group: Group, *, linked_members: Iterable[str] = ()) -> GroupResponse:
    return GroupResponse(
        ch_tier=group.ch_tier,
        description=group.description,
        linked_members=[member for member in linked_members if member not in group.members],
        members=group.members,
        name=group.name,
        org_ids=group.org_ids,
        roles=group.roles,
        scope=group.scope,
        source_id=group.source_id,
        source_provider=group.source_provider,
    )


def _refuse_unknown_org_ids(*, org_ids: Iterable[str], request: Request) -> None:
    """Refuse 422 ``unknown_org`` for an entry that is neither a registered org's name nor its tenant id.

    Raises:
        UnreadableOrgError: Answered 503, an entry is unknown while an org file does not load, since it may be that org's.
    """
    orgs = registered_orgs(request)
    unknown = [marker for marker in org_ids if not resolve_orgs([marker], orgs)]
    if not unknown:
        return
    if broken := sorted(unreadable_orgs(request)):
        raise UnreadableOrgError(broken)
    listed = ", ".join(repr(marker) for marker in dict.fromkeys(unknown))
    problem = f"org_ids names no registered org by name or tenant id: {listed}"
    error = FieldError(field="org_ids", location="body", detail=problem, code="unknown_org")
    raise ProblemError(422, problem, code="unknown_org", errors=[error])


def _refuse_bad_ch_tier(
    *, ch_tier: str, changes_ch_tier: bool, request: Request, roles: Iterable[str]
) -> None:
    """Refuse 422 ``invalid_ch_tier`` for a new tier the catalogue lacks, or one not read only on a group whose roles hold ``query:direct``."""
    if not ch_tier:
        return
    tiers = {tier.name: tier for tier in default_tiers()}
    tier = tiers.get(ch_tier)
    if tier is None:
        if not changes_ch_tier:
            return
        problem = f"ch_tier {ch_tier!r} is not a ClickHouse tier: use one of {', '.join(tiers)}"
    else:
        refusal = tier.read_only_refusal()
        action = scopes_dict["query_direct"]
        config = live_role_config(request) or RoleConfig.load_builtin()
        if refusal is None or not any(config.has_permission(role, action) for role in roles):
            return
        problem = f"{refusal}, and a group holding {action} takes a read-only tier"
    error = FieldError(field="ch_tier", location="body", detail=problem, code="invalid_ch_tier")
    raise ProblemError(422, problem, code="invalid_ch_tier", errors=[error])


def _is_known_source_provider(*, name: str, request: Request) -> bool:
    """Whether a login can answer for provider *name*: SCIM's stamp, a binding, a registered OIDC provider or the proxy provider while the proxy headers are trusted."""
    if name == SCIM_SOURCE_PROVIDER:
        return True
    bindings = provider_bindings(request)
    if (name in bindings) or (name in bindings.values()):
        return True
    settings = getattr(request.app.state, "settings", None)
    # The proxy provider answers logins only through the trusted X-Oidc-* headers.
    if (
        settings is not None
        and settings.auth.trust_proxy_auth_headers
        and name == settings.auth.proxy_provider
    ):
        return True
    registry = getattr(request.app.state, "oidc_provider_registry", None)
    if registry is None:
        return False
    # A provider file that does not load answers for no login, so it names no known provider.
    try:
        return registry.get(name) is not None
    except UnreadableResourceError as exc:
        logger.warning(
            "OIDC provider file did not load, so a group cannot link to it",
            error=str(exc),
            provider=name,
        )
        return False


def _link_changes(
    *, before: Group | None, source_id: str, source_provider: str
) -> tuple[bool, bool]:
    """Whether a write leaving a group with *source_id* and *source_provider* changes each of them from *before*, the group as stored (None for a new one)."""
    stored_id = before.source_id if before is not None else ""
    stored_provider = before.source_provider if before is not None else ""
    return source_id != stored_id, source_provider != stored_provider


def _refuse_bad_link(
    *,
    changes_source_id: bool,
    changes_source_provider: bool,
    name: str,
    request: Request,
    source_id: str,
    source_provider: str,
) -> None:
    """Refuse a source ID or provider the request changes to one no login could use to reach group *name* alone.

    *source_id* and *source_provider* are the values the group would hold; *changes_source_id* and *changes_source_provider* say whether the write changes each (:func:`_link_changes`). Only a changed value is checked, so a stored value these rules would now refuse (a SCIM externalId, a deleted provider) never blocks an edit.
    """
    if changes_source_id:
        _refuse_malformed_source_id(source_id=source_id)
    if changes_source_provider and source_provider:
        _refuse_unknown_source_provider(name=source_provider, request=request)
    changes_link = (changes_source_id) or (changes_source_provider)
    if changes_link and source_id and not (source_provider):
        raise ProblemError(
            422,
            "a source_id needs a source_provider naming the provider whose logins it answers",
            code="missing_source_provider",
        )
    if not (changes_source_id) or not (source_id):
        return
    groups = request.app.state.group_store.list()
    if source_id_holder(groups=groups, name=name, source_id=source_id) is not None:
        raise ProblemError(
            409, f"source_id {source_id!r} is already another group's", code="conflict"
        )


def _refuse_identifier_collision(
    *, groups: list[Group], name: str, source_id: str, target: str
) -> None:
    """Refuse a write giving group *target* a *name* that is another group's source ID or a *source_id* that is another group's name (:func:`identifier_holder`). Pass empty for the one the write leaves alone."""
    holder = identifier_holder(exclude=target, groups=groups, name=name, source_id=source_id)
    if holder is None:
        return
    if name and holder.source_id == name:
        message = f"name {name!r} is already another group's source_id"
    else:
        message = f"source_id {source_id!r} is already another group's name"
    raise ProblemError(409, message, code="identifier_taken")


def _refuse_malformed_source_id(*, source_id: str) -> None:
    """Refuse a source ID no login could assert: one past the length cap, padded with whitespace or carrying a control character."""
    problem = ""
    if len(source_id) > _LINK_FIELD_MAX_LENGTH:
        problem = f"source_id is at most {_LINK_FIELD_MAX_LENGTH} characters"
    # Both login paths strip each asserted group, so a padded source ID could never match one.
    elif source_id != source_id.strip():
        problem = "source_id must not start or end with whitespace"
    elif any(unicodedata.category(character) == "Cc" for character in source_id):
        problem = "source_id must not contain control characters"
    if problem:
        raise ProblemError(422, problem, code="invalid_source_id")


def _refuse_unknown_source_provider(*, name: str, request: Request) -> None:
    """Refuse a source provider no login answers for, echoing it only when it is within the length cap."""
    if len(name) > _LINK_FIELD_MAX_LENGTH:
        message = f"source_provider is at most {_LINK_FIELD_MAX_LENGTH} characters"
    elif not (_is_known_source_provider(name=name, request=request)):
        message = (
            f"source_provider {name!r} is not a provider a login answers for: use an OIDC "
            "provider name, an auth.source_provider_bindings entry, 'scim' or "
            "auth.proxy_provider while the proxy headers are trusted"
        )
    else:
        return
    raise ProblemError(422, message, code="invalid_source_provider")


def check_role_assignment(request: Request, user, roles: Iterable[str], scope: Scope) -> None:
    """Refuse a change to who holds a group's roles unless the caller could grant them.

    Giving a group a role or taking one away, adding a member or removing one, and
    changing the provider id an IdP login resolves the group by all change who
    holds its roles. Each needs the caller to hold every permission those roles
    grant, at a scope covering the group's (:func:`~dfe_engine.auth.models.ungrantable_roles`).
    role:write defines roles and hands none out. Without this a group:write holder
    could make itself admin, or strip admin from everyone else, and an admin of one
    org could act as another's.

    Args:
        request: The request, for the role configuration and auth settings.
        user: The caller.
        roles: The roles whose holders the change affects.
        scope: The scope the group's roles bind at.

    Raises:
        AuthorizationError: 403 naming the roles the caller may not hand out or take away.
    """
    if not request.app.state.settings.auth.enabled:
        return
    role_config = live_role_config(request) or RoleConfig.load_builtin()
    missing = ungrantable_roles(user, roles, scope, role_config=role_config)
    if missing:
        reason = f"cannot grant or remove role(s) granting more than you hold: {missing}"
        audit_permission_denied(user.user_id, scopes_dict["role_write"], user.roles, reason)
        raise AuthorizationError(reason)


def _reaches_sql(*, group: Group, request: Request) -> bool:
    """Whether *group* names orgs, sets a ClickHouse tier or holds a role granting ``query:direct``."""
    if (group.org_ids) or (group.ch_tier):
        return True
    config = live_role_config(request) or RoleConfig.load_builtin()
    action = scopes_dict["query_direct"]
    return any(config.has_permission(role, action) for role in group.roles)


def check_group_reach(*, group: Group, request: Request, user) -> None:
    """Refuse to give *group* to an account, an API key or an IdP link unless the caller may hand out what it reads.

    :func:`check_role_assignment` judges the group's roles alone. Its ``org_ids``, its ``ch_tier`` and a role granting ``query:direct`` decide what its ClickHouse user reads, so giving a group with any of them needs system:write system-wide or a place in the group. *group* is as it would be stored.

    Raises:
        AuthorizationError: 403 naming system:write.
    """
    if _reaches_sql(group=group, request=request):
        _refuse_outsider(
            doing=f"giving group {group.name!r}", group=group, request=request, user=user
        )


def check_role_reach(*, role: str, request: Request, user) -> None:
    """Refuse to add ``query:direct`` to *role* unless the caller may hand out what each group holding it reads (:func:`check_group_reach`).

    Raises:
        AuthorizationError: 403 naming system:write.
    """
    for group in request.app.state.group_store.list():
        if role in group.roles:
            doing = f"adding {scopes_dict['query_direct']} to a role of group {group.name!r}"
            _refuse_outsider(doing=doing, group=group, request=request, user=user)


def _refuse_outsider(*, doing: str, group: Group, request: Request, user) -> None:
    """Refuse *doing* to a caller outside *group* that does not hold system:write system-wide."""
    action = scopes_dict["system_write"]
    if not request.app.state.settings.auth.enabled or reads_every_org(request, user, action):
        return
    if group.name in groups_granting(user.groups, request.app.state.group_store):
        return
    reason = (
        f"{doing} needs {action} system-wide or membership of the group, since a group that "
        f"names orgs, sets a ClickHouse tier or grants {scopes_dict['query_direct']} decides "
        "what its members read"
    )
    audit_permission_denied(user.user_id, action, user.roles, reason)
    raise AuthorizationError(reason)


def check_group_changes(
    *,
    after: Iterable[str],
    before: Iterable[str],
    groups: list[Group],
    request: Request,
    user,
    provider_acts: bool = False,
) -> None:
    """Refuse an account write that changes the groups it holds unless the caller could grant each gained or lost group's roles, and give each gained one (:func:`check_group_reach`).

    *before* and *after* are the names of the groups the account holds now and would hold once written (:func:`~dfe_engine.auth.membership.groups_held`, :func:`~dfe_engine.auth.membership.groups_held_after`), so a change by membership and one through an IdP-owned account's link are both seen. *groups* is every stored group, listed once per request. *provider_acts* says an IdP's connector makes the write, whose word on who holds a group is taken.
    """
    by_name = {group.name: group for group in groups}
    gained = set(after) - set(before)
    for name in sorted(set(before) ^ set(after)):
        group = by_name.get(name)
        if group is None:
            continue
        check_role_assignment(
            request=request, roles=group.roles, scope=scope_of(group=group), user=user
        )
        if name in gained and not provider_acts:
            check_group_reach(group=group, request=request, user=user)


def _org_role_message(*, account_org: str, group: str, username: str) -> str:
    """The refusal naming *username*, its org and the group it may not hold."""
    return (
        f"Account {username!r} belongs to org {account_org!r}, and an org account holds "
        f"only its own org's admin or viewer group, so group {group!r} is refused"
    )


def _link_holders(
    *, groups: Iterable[Group], request: Request, skip_unreadable: bool = True
) -> dict[str, list[str]]:
    """The accounts holding each linked group in *groups* through an IdP sign-in its link matches, by group name, read in one pass over the accounts."""
    unlisted = [group.model_copy(update={"members": []}) for group in groups if group.source_id]
    if not (unlisted):
        return {}
    bindings = provider_bindings(request)
    holders = {group.name: [] for group in unlisted}
    for account in request.app.state.account_store.scan(skip_unreadable=skip_unreadable):
        if (account.is_link_record) or (account.is_soft_deleted):
            continue
        held = groups_held_by(
            account.username,
            account.groups,
            account.source_provider,
            unlisted,
            bindings=bindings,
            identities=account.identities,
        )
        for group in held:
            holders[group.name].append(account.username)
    return holders


def org_link_holders(*, group: Group, request: Request) -> list[str]:
    """The accounts that would hold *group*, as it would be stored, through an IdP sign-in its link matches.

    Raises:
        AccountFileError: An account file doesn't load, so whether it holds the group is unknown.
    """
    holders = _link_holders(groups=[group], request=request, skip_unreadable=False)
    return holders.get(group.name, [])


def org_role_refusal(*, group: Group, members: Iterable[str], request: Request) -> str | None:
    """Why *group*, as it would be stored, may not be held by one of *members*, else None."""
    store = request.app.state.account_store
    home = bound_org(account_org="", request=request)
    for username in sorted(set(members)):
        account = store.get(username)
        if account is None:
            continue
        breach = org_role_breach(account_org=account.org, groups=[group], home_org=home)
        if breach is not None:
            return _org_role_message(account_org=account.org, group=breach, username=username)
    return None


def refuse_org_role_breach(
    *, account_org: str, groups: Iterable[Group], request: Request, username: str
) -> None:
    """Refuse 422 ``org_role_only`` when an account of an org other than yours would hold *groups* outside that org's admin and viewer roles."""
    home = bound_org(account_org="", request=request)
    breach = org_role_breach(account_org=account_org, groups=groups, home_org=home)
    if breach is not None:
        raise ProblemError(
            422,
            _org_role_message(account_org=account_org, group=breach, username=username),
            code="org_role_only",
        )


def refuse_org_role_members(*, group: Group, members: Iterable[str], request: Request) -> None:
    """Refuse 422 ``org_role_only`` when *group*, as it would be stored, may not be held by one of *members*."""
    refusal = org_role_refusal(group=group, members=members, request=request)
    if refusal is not None:
        raise ProblemError(422, refusal, code="org_role_only")


def _refuse_last_admin_group_change(
    request: Request, *, group_name: str, after: Group | None
) -> None:
    """Raise 409 ``last_admin`` when replacing *group_name* with *after* (None deletes it) leaves no usable system admin."""
    from dfe_engine.auth import admin_retirement

    if not admin_retirement.locks_out_last_admin_by_group_change(
        request.app.state.account_store,
        request.app.state.group_store,
        bindings=provider_bindings(request),
        group_name=group_name,
        after=after,
    ):
        return
    raise ProblemError(
        409,
        f"Cannot change '{group_name}': it would leave no usable system admin "
        "other than break-glass",
        code="last_admin",
    )


def _refuse_last_admin_member_removals(
    request: Request,
    *,
    group_name: str,
    removed: Iterable[str],
) -> None:
    """Raise 409 when dropping *removed* from *group_name* leaves no usable system admin."""
    from dfe_engine.auth import admin_retirement

    dropped = sorted({name for name in removed if name})
    if not dropped:
        return
    if not admin_retirement.locks_out_last_admin_by_member_removals(
        request.app.state.account_store,
        request.app.state.group_store,
        bindings=provider_bindings(request),
        group_name=group_name,
        removed=dropped,
    ):
        return
    raise ProblemError(
        409,
        f"Cannot remove the last usable system admin other than break-glass from '{group_name}'",
        code="last_admin",
    )


# -- Endpoints ------------------------------------------------


def _refuse_new_group(*, body: CreateGroupRequest, request: Request, user) -> bool:
    """Raise every refusal a group create answers before it writes, and return whether the caller sees every group."""
    target = Group(name=body.name)
    check_action(request, user, scopes_dict["group_write"], scope=scope_of(target))
    _refuse_org_admin_at_system_scope(name=body.name, roles=body.roles, scope=target.scope)
    if body.source_id or body.source_provider:
        _refuse_link_below_system_scope(request, user)
    check_role_assignment(request, user, body.roles, scope_of(target))
    if (body.ch_tier) or (body.org_ids):
        check_platform_action(request, user, scopes_dict["system_write"])
    _refuse_bad_ch_tier(
        ch_tier=body.ch_tier, changes_ch_tier=True, request=request, roles=body.roles
    )
    _refuse_unknown_org_ids(org_ids=body.org_ids, request=request)

    changes_source_id, changes_source_provider = _link_changes(
        before=None, source_id=body.source_id, source_provider=body.source_provider
    )
    _refuse_bad_link(
        changes_source_id=changes_source_id,
        changes_source_provider=changes_source_provider,
        name=body.name,
        request=request,
        source_id=body.source_id,
        source_provider=body.source_provider,
    )
    # After the link checks: a Group cannot hold a source_id without its provider.
    stored = Group(
        name=body.name,
        org_ids=body.org_ids,
        roles=body.roles,
        source_id=body.source_id,
        source_provider=body.source_provider,
    )
    if (body.members) or (body.source_id):
        check_group_reach(group=stored, request=request, user=user)
    refuse_org_role_members(
        group=stored,
        members=[*body.members, *org_link_holders(group=stored, request=request)],
        request=request,
    )
    store: GroupStore = request.app.state.group_store
    # Names are unique across every org, so a caller that cannot see every group learns only this.
    unavailable = ProblemError(409, f"Group name '{body.name}' is not available", code="conflict")
    sees_every_group = reads_every_org(request, user, scopes_dict["group_read"])
    try:
        _refuse_identifier_collision(
            groups=store.list(), name=body.name, source_id=body.source_id, target=body.name
        )
    except ProblemError as exc:
        if sees_every_group:
            raise
        raise unavailable from exc
    # A taken name is caught here too, though create() still decides a race.
    if store.get(body.name) is not None:
        if not sees_every_group:
            raise unavailable
        raise ProblemError(409, f"Group '{body.name}' already exists", code="conflict")
    return sees_every_group


async def refuse_new_group(body: CreateGroupRequest, request: Request, user: CurrentUser) -> None:
    """FastAPI dependency: answer a create's own refusals before its re-auth grant is asked for."""
    _refuse_new_group(body=body, request=request, user=user)


async def require_new_group_reauth(
    body: CreateGroupRequest, request: Request, user: CurrentUser, reauth: ReauthGrant = ""
) -> None:
    """FastAPI dependency: the caller's re-auth grant for the group the body creates."""
    target = grant_target(kind="group", name=body.name)
    refuse_without_grant(reauth=reauth, request=request, target=target, user=user)


@router.post(
    "",
    response_model=GroupResponse,
    status_code=201,
    dependencies=[Depends(refuse_new_group), Depends(require_new_group_reauth)],
)
async def create_group(
    body: CreateGroupRequest,
    user: CurrentUser,
    request: Request,
):
    """Create a new system-wide RBAC group."""
    from dfe_engine.auth.membership import sync_account_groups_for_membership_change

    sees_every_group = _refuse_new_group(body=body, request=request, user=user)
    store: GroupStore = request.app.state.group_store
    account_store: AccountStore = request.app.state.account_store
    unavailable = ProblemError(409, f"Group name '{body.name}' is not available", code="conflict")
    # Off the event loop, ahead of the create, which would clear them on it.
    if store.deletes.claimed({body.name}):
        await run_blocking(functools.partial(store.finish_delete, body.name))
    # create() decides, not get(): get() reports a stored group that does not load as absent.
    try:
        group = store.create(
            description=body.description,
            members=body.members,
            name=body.name,
            roles=body.roles,
            source_id=body.source_id,
            source_provider=body.source_provider,
            ch_tier=body.ch_tier,
            org_ids=body.org_ids,
        )
    except GroupExistsError as exc:
        if not sees_every_group:
            raise unavailable from exc
        raise ProblemError(409, f"Group '{body.name}' already exists", code="conflict") from exc
    request_ch_rbac_reconcile(request.app.state)
    sync_account_groups_for_membership_change(
        account_store,
        group.name,
        added=group.members,
    )
    audit_group_change(
        user.user_id,
        group.name,
        "created",
        {
            "roles": group.roles,
            "scope": group.scope,
            "members": group.members,
            "source_id": group.source_id,
            "source_provider": group.source_provider,
            "ch_tier": group.ch_tier,
            "org_ids": group.org_ids,
        },
    )
    return _response(group)


_SEARCH_FIELDS = ("name", "description")


GroupsList = Annotated[
    ListQuery,
    Depends(list_query(order_by=("name", "scope"), tiebreak="name", search=_SEARCH_FIELDS)),
]


@router.get("", response_model=Page[GroupResponse])
async def list_groups(
    user: CurrentUser,
    request: Request,
    query: GroupsList,
):
    """List groups visible to the caller (own memberships + scope grants), paginated."""
    store: GroupStore = request.app.state.group_store
    visible = visible_groups(request, user, store.list())
    linked = _link_holders(groups=visible, request=request)
    rows = [_response(g, linked_members=linked.get(g.name, [])).model_dump() for g in visible]
    rows = filter_by_search(rows, query)
    rows = sort_by_order(rows, query.order_by)
    summaries = [GroupResponse.model_validate(row) for row in rows]
    return paginate(summaries, query)


@router.get("/{name}", response_model=GroupResponse)
async def get_group(
    name: str,
    user: CurrentUser,
    request: Request,
):
    """Get a single group by name (404 when not visible to the caller)."""
    group = _visible_group(request, user, name)
    linked = _link_holders(groups=[group], request=request)
    return _response(group, linked_members=linked.get(group.name, []))


class _GroupChange(NamedTuple):
    """A group update that passed its refusals: the stored group and the IdP link it will carry."""

    existing: Group
    source_id: str
    source_provider: str
    changes_source_id: bool
    changes_source_provider: bool


def _refuse_group_update(
    *, body: UpdateGroupRequest, name: str, request: Request, user
) -> _GroupChange:
    """Raise every refusal a group update answers before it writes."""
    store: GroupStore = request.app.state.group_store
    existing = _visible_group(request, user, name)
    check_action(request, user, scopes_dict["group_write"], scope=scope_of(existing))
    if body.roles is not None:
        _refuse_org_admin_at_system_scope(name=name, roles=body.roles, scope=existing.scope)
    changes_members = body.members is not None and set(body.members) != set(existing.members)
    changes_roles = (body.roles is not None) and (set(body.roles) != set(existing.roles))
    changes_description = (body.description is not None) and (
        body.description != existing.description
    )
    ch_tier = existing.ch_tier if body.ch_tier is None else body.ch_tier
    changes_ch_tier = ch_tier != existing.ch_tier
    org_ids = existing.org_ids if body.org_ids is None else body.org_ids
    changes_org_ids = set(org_ids) != set(existing.org_ids)
    needs_system_write = (changes_ch_tier) or (changes_org_ids)
    # Its IdP link stays writable, so an org's own IdP group can decide who holds the role.
    if (changes_roles) or (changes_description) or (changes_members) or (needs_system_write):
        _refuse_org_role_group_change(group=existing)
    if needs_system_write:
        check_platform_action(request, user, scopes_dict["system_write"])
    source_id = existing.source_id if body.source_id is None else body.source_id
    source_provider = (
        existing.source_provider if body.source_provider is None else body.source_provider
    )
    changes_source_id, changes_source_provider = _link_changes(
        before=existing, source_id=source_id, source_provider=source_provider
    )
    changes_link = (changes_source_id) or (changes_source_provider)
    if changes_link:
        _refuse_link_below_system_scope(request, user)
    if (body.roles is not None) or (changes_members) or (changes_link):
        # Members and linked logins keep, gain or lose the roles before and after. A role removed counts too.
        roles_after = body.roles if body.roles is not None else existing.roles
        check_role_assignment(request, user, [*existing.roles, *roles_after], scope_of(existing))
        gives_group = (
            (not (set(body.members or ()) <= set(existing.members)))
            or (not (set(roles_after) <= set(existing.roles)))
            or ((changes_link) and (bool(source_id)))
        )
        if gives_group:
            check_group_reach(
                group=existing.model_copy(update={"org_ids": org_ids, "roles": roles_after}),
                request=request,
                user=user,
            )
    if (changes_ch_tier) or (changes_roles):
        _refuse_bad_ch_tier(
            ch_tier=ch_tier,
            changes_ch_tier=changes_ch_tier,
            request=request,
            roles=body.roles if body.roles is not None else existing.roles,
        )
    if changes_org_ids:
        _refuse_unknown_org_ids(org_ids=org_ids, request=request)
    _refuse_bad_link(
        changes_source_id=changes_source_id,
        changes_source_provider=changes_source_provider,
        name=name,
        request=request,
        source_id=source_id,
        source_provider=source_provider,
    )
    if changes_source_id:
        _refuse_identifier_collision(groups=store.list(), name="", source_id=source_id, target=name)
    if (body.roles is not None) or (changes_members) or (changes_link) or (changes_org_ids):
        stored = existing.model_copy(
            update={
                "org_ids": org_ids,
                "roles": body.roles if body.roles is not None else existing.roles,
                "source_id": source_id,
                "source_provider": source_provider,
            }
        )
        # A members-only change leaves who signs in through the link as it was.
        linked = (
            org_link_holders(group=stored, request=request)
            if (body.roles is not None) or (changes_link) or (changes_org_ids)
            else []
        )
        members = body.members if body.members is not None else existing.members
        refuse_org_role_members(group=stored, members=[*members, *linked], request=request)
    kept = existing.members
    # Recovery credentials before last-admin: de-roling the admin group is 403, not 409.
    if body.roles is not None:
        store.protected.check_group_update(name, {"roles": body.roles})
    if body.members is not None:
        kept = list(dict.fromkeys(body.members))
        # Recovery credentials before last-admin: a drop of admin/breakglass is 403, not 409.
        store.protected.check_members_replaced(name, existing.members, kept)
    if (body.roles is not None) or (changes_members) or (changes_link):
        after = existing.model_copy(
            update={
                "members": kept,
                "roles": body.roles if body.roles is not None else existing.roles,
                "source_id": source_id,
                "source_provider": source_provider,
            }
        )
        _refuse_last_admin_group_change(request, group_name=name, after=after)
    return _GroupChange(
        changes_source_id=changes_source_id,
        changes_source_provider=changes_source_provider,
        existing=existing,
        source_id=source_id,
        source_provider=source_provider,
    )


async def refuse_group_update(
    body: UpdateGroupRequest, name: str, request: Request, user: CurrentUser
) -> None:
    """FastAPI dependency: answer an update's own refusals before its re-auth grant is asked for."""
    _refuse_group_update(body=body, name=name, request=request, user=user)


@router.put(
    "/{name}",
    response_model=GroupResponse,
    dependencies=[Depends(refuse_group_update), Depends(require_group_reauth)],
    responses={
        409: {
            "description": (
                "last_admin: the change would leave no usable system admin other than break-glass"
            ),
        },
    },
)
async def update_group(
    name: str,
    body: UpdateGroupRequest,
    user: CurrentUser,
    request: Request,
):
    """Update group roles, description, members, IdP link, orgs or ClickHouse tier (group:write at the group's scope)."""
    from dfe_engine.auth.membership import sync_account_groups_for_membership_change

    store: GroupStore = request.app.state.group_store
    account_store: AccountStore = request.app.state.account_store
    change = _refuse_group_update(body=body, name=name, request=request, user=user)
    existing = change.existing
    source_id, source_provider = change.source_id, change.source_provider
    changes_source_id = change.changes_source_id
    changes_source_provider = change.changes_source_provider
    changes_link = (changes_source_id) or (changes_source_provider)
    update_fields: dict[str, object] = {}
    details: dict[str, object] = {}
    if body.roles is not None:
        update_fields["roles"] = body.roles
        details["roles"] = body.roles
    if body.description is not None:
        update_fields["description"] = body.description
    if body.ch_tier is not None and body.ch_tier != existing.ch_tier:
        update_fields["ch_tier"] = body.ch_tier
        details["ch_tier"] = {"after": body.ch_tier, "before": existing.ch_tier}
    if body.org_ids is not None and set(body.org_ids) != set(existing.org_ids):
        org_ids = list(dict.fromkeys(body.org_ids))
        update_fields["org_ids"] = org_ids
        details["org_ids"] = {"after": org_ids, "before": existing.org_ids}
    # A link resent unchanged is no change, so the audit's fields leave it out.
    if changes_source_id:
        update_fields["source_id"] = source_id
    if changes_source_provider:
        update_fields["source_provider"] = source_provider
    if changes_link:
        details["source_id"] = {"after": source_id, "before": existing.source_id}
        details["source_provider"] = {
            "after": source_provider,
            "before": existing.source_provider,
        }
    if body.members is not None:
        seen: set[str] = set()
        deduped: list[str] = []
        for username in body.members:
            if username not in seen:
                seen.add(username)
                deduped.append(username)
        update_fields["members"] = deduped
        old_members = set(existing.members)
        new_members = set(deduped)
        details["members_added"] = sorted(new_members - old_members)
        details["members_removed"] = sorted(old_members - new_members)
        group = store.update(name, allow_protected=False, **update_fields)
        sync_account_groups_for_membership_change(
            account_store,
            name,
            added=new_members - old_members,
            removed=old_members - new_members,
        )
    else:
        group = store.update(name, allow_protected=False, **update_fields)
    request_ch_rbac_reconcile(request.app.state)
    audit_group_change(
        user.user_id, group.name, "updated", {"fields": sorted(update_fields), **details}
    )
    return _response(group)


@router.post(
    "/{name}/members",
    response_model=GroupResponse,
    status_code=200,
    dependencies=[Depends(require_group_reauth)],
)
async def add_member(
    name: str,
    body: AddMemberRequest,
    user: CurrentUser,
    request: Request,
):
    """Add a member to a group (idempotent, checked at the group's scope)."""
    from dfe_engine.auth.membership import sync_account_groups_for_membership_change

    store: GroupStore = request.app.state.group_store
    account_store: AccountStore = request.app.state.account_store
    existing = _visible_group(request, user, name)
    check_action(request, user, scopes_dict["group_add_member"], scope=scope_of(existing))
    _refuse_org_role_group_change(group=existing)
    if body.username not in existing.members:
        # The new member takes every role the group carries.
        check_role_assignment(request, user, existing.roles, scope_of(existing))
        check_group_reach(group=existing, request=request, user=user)
        refuse_org_role_members(group=existing, members=[body.username], request=request)
    store.add_member(name, body.username)
    sync_account_groups_for_membership_change(
        account_store,
        name,
        added=[body.username],
    )
    audit_group_change(user.user_id, name, "member_added", {"member": body.username})
    group = store.get(name)
    if group is None:  # deleted concurrently between the mutation and re-fetch
        raise _not_found(name)
    return _response(group)


@router.delete(
    "/{name}/members/{username}",
    response_model=GroupResponse,
    status_code=200,
    dependencies=[Depends(require_group_reauth)],
)
async def remove_member(
    name: str,
    username: str,
    user: CurrentUser,
    request: Request,
):
    """Remove a member from a group (checked at the group's scope)."""
    from dfe_engine.auth.membership import sync_account_groups_for_membership_change

    store: GroupStore = request.app.state.group_store
    account_store: AccountStore = request.app.state.account_store
    existing = _visible_group(request, user, name)
    check_action(request, user, scopes_dict["group_remove_member"], scope=scope_of(existing))
    _refuse_org_role_group_change(group=existing)
    if username in existing.members:
        # The member loses every role the group carries.
        check_role_assignment(request, user, existing.roles, scope_of(existing))
        # Recovery credentials before last-admin: a drop of admin/breakglass is 403, not 409.
        store.protected.check_member_removal(name, [username])
        _refuse_last_admin_member_removals(request, group_name=name, removed=[username])
    store.remove_member(name, username)
    sync_account_groups_for_membership_change(
        account_store,
        name,
        removed=[username],
    )
    audit_group_change(user.user_id, name, "member_removed", {"member": username})
    group = store.get(name)
    if group is None:  # deleted concurrently between the mutation and re-fetch
        raise _not_found(name)
    return _response(group)


@router.delete(
    "/{name}",
    status_code=204,
    dependencies=[Depends(require_group_reauth)],
    responses={
        409: {
            "description": (
                "last_admin: deleting the group would leave no usable system admin other "
                "than break-glass"
            ),
        },
    },
)
async def delete_group(
    name: str,
    user: CurrentUser,
    request: Request,
):
    """Delete a group and drop its members from it (checked at the group's scope)."""
    store: GroupStore = request.app.state.group_store
    existing = _visible_group(request, user, name)
    check_action(request, user, scopes_dict["group_delete"], scope=scope_of(existing))
    _refuse_org_role_group_change(group=existing)
    if (existing.members) or (existing.source_id):
        # Its members and every login its source ID answers lose the roles it carries.
        check_role_assignment(
            request=request, roles=existing.roles, scope=scope_of(group=existing), user=user
        )
    members = list(existing.members)
    # The whole removal is checked before any of it is applied, as a member removal is.
    store.protected.check_member_removal(name, members)
    _refuse_last_admin_group_change(request, group_name=name, after=None)
    try:
        delete_group_with_members(
            store,
            request.app.state.account_store,
            name,
            members,
            attributes=request.app.state.group_sensitive_attributes,
        )
    except GroupHasMembersError as exc:
        raise ProblemError(409, str(exc), code="conflict") from exc
    await run_blocking(functools.partial(clear_deleted_group, request.app.state, name))
    request_ch_rbac_reconcile(request.app.state)
    audit_group_change(
        admin_id=user.user_id,
        change="deleted",
        details={
            "members": members,
            "source_id": existing.source_id,
            "source_provider": existing.source_provider,
        },
        group_name=name,
    )
    # Last, so a key that can't be written leaves the delete audited and its access taken away.
    await run_blocking(
        functools.partial(
            drop_group_from_keys,
            actor=user.user_id,
            group=existing,
            key_store=request.app.state.api_key_store,
        )
    )


# -- Attributes -----------------------------------------------
#
# Non-sensitive attributes ride inline on the Group model. Sensitive attributes
# live in the separate keyed store (never inline, so a broad group read cannot
# leak them). Both sensitive endpoints require the group to exist first.


@router.get(
    "/{name}/attributes",
    dependencies=[Depends(require_platform_action(scopes_dict["group_attributes_read"]))],
)
async def get_group_attributes(
    name: str,
    user: CurrentUser,
    request: Request,
):
    """Read a group's non-sensitive attribute blob (404 if the group is missing)."""
    store: GroupStore = request.app.state.group_store
    group = store.get(name)
    if group is None:
        raise ProblemError(404, f"Group '{name}' not found", code="not_found")
    return {"attributes": group.attributes}


@router.put(
    "/{name}/attributes",
    dependencies=[
        Depends(require_action(scopes_dict["group_attributes_write"])),
        Depends(require_group_reauth),
    ],
)
async def put_group_attributes(
    name: str,
    body: AttributesRequest,
    user: CurrentUser,
    request: Request,
):
    """Full-replace a group's non-sensitive attribute blob (404 if missing)."""
    store: GroupStore = request.app.state.group_store
    try:
        group = store.set_attributes(name, body.attributes)
    except KeyError as exc:
        raise ProblemError(404, f"Group '{name}' not found", code="not_found") from exc
    audit_group_change(user.user_id, name, "attributes_updated")
    return {"attributes": group.attributes}


@router.get(
    "/{name}/sensitive-attributes",
    dependencies=[Depends(require_platform_action(scopes_dict["group_attributes_read_sensitive"]))],
)
async def get_group_sensitive_attributes(
    name: str,
    user: CurrentUser,
    request: Request,
):
    """Read a group's SENSITIVE attribute blob from the separate keyed store.

    The group must exist first (404 otherwise), so a sensitive read cannot probe
    for groups that are not there.
    """
    store: GroupStore = request.app.state.group_store
    if store.get(name) is None:
        raise ProblemError(404, f"Group '{name}' not found", code="not_found")
    return {"attributes": request.app.state.group_sensitive_attributes.get(name)}


@router.put(
    "/{name}/sensitive-attributes",
    dependencies=[
        Depends(require_action(scopes_dict["group_attributes_write_sensitive"])),
        Depends(require_group_reauth),
    ],
)
async def put_group_sensitive_attributes(
    name: str,
    body: AttributesRequest,
    user: CurrentUser,
    request: Request,
):
    """Full-replace a group's SENSITIVE attribute blob (404 if the group is missing)."""
    store: GroupStore = request.app.state.group_store
    if store.get(name) is None:
        raise ProblemError(404, f"Group '{name}' not found", code="not_found")
    request.app.state.group_sensitive_attributes.put(name, body.attributes)
    audit_group_change(user.user_id, name, "sensitive_attributes_updated")
    return {"attributes": request.app.state.group_sensitive_attributes.get(name)}
