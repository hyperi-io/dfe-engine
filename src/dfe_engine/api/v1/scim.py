#  Project:      dfe-engine
#  File:         api/v1/scim.py
#  Purpose:      SCIM 2.0 User/Group provisioning face over the account/group stores
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""SCIM 2.0 provisioning endpoints (RFC 7643/7644).

External IdPs (Okta, Entra) push users and groups into DFE here. This is an
ADDITIVE face over the SAME gitops-backed
:class:`~dfe_engine.auth.accounts.AccountStore` /
:class:`~dfe_engine.auth.groups.GroupStore` used by the native
``/auth/accounts`` and ``/auth/groups`` routers - a SCIM ``User`` IS an
``Account``, a SCIM ``Group`` IS a ``Group``.

Mounted under ``/api/v1/scim/v2``::

    GET|POST            /Users
    GET|PUT|PATCH|DELETE /Users/{id}
    GET|POST            /Groups
    GET|PUT|PATCH|DELETE /Groups/{id}
    GET  /ServiceProviderConfig
    GET  /ResourceTypes
    GET  /Schemas

Resource ``id`` == the store key (username / group name). A user's is made from its
``userName``, which is stored beside it unchanged. Writes are gated
behind the same RBAC actions as the native routers. Discovery endpoints are
open (IdPs probe them before presenting a token). Responses use the SCIM
media type and the SCIM error envelope.
"""

import functools
import hashlib
import json
import re
from collections.abc import Callable, Collection
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from scalo.concurrency import run_blocking
from scalo.logger import logger
from scim2_models import (
    AuthenticationScheme,
    Bulk,
    ChangePassword,
    Context,
    Error,
    ETag,
    Filter,
    ListResponse,
    Patch,
    PatchOp,
    ResourceType,
    Schema,
    ServiceProviderConfig,
    Sort,
)
from scim2_models import (
    Group as ScimGroup,
)
from scim2_models import (
    User as ScimUser,
)

from dfe_engine.api.deps import (
    CurrentUser,
    ReauthGrant,
    accept_connector_key,
    clear_deleted_group,
    is_own_account,
    provider_bindings,
    refuse_without_grant,
    require_platform_action,
    require_scim_group_reauth,
    require_scim_user_reauth,
)
from dfe_engine.api.password_floor import below_floor
from dfe_engine.api.v1.account_groups import (
    check_group_changes,
    check_group_reach,
    check_role_assignment,
    org_link_holders,
    org_role_refusal,
    scope_of,
)
from dfe_engine.auth.accounts import (
    Account,
    AccountExistsError,
    AccountFileError,
    AccountStore,
    delete_link_records,
)
from dfe_engine.auth.audit import audit_account_change, audit_group_change
from dfe_engine.auth.groups import (
    Group,
    GroupExistsError,
    GroupHasMembersError,
    identifier_holder,
    source_id_holder,
)
from dfe_engine.auth.identity_links import link_candidates
from dfe_engine.auth.jit import API_KEY_SUBJECT_PREFIX, JitProvisioner
from dfe_engine.auth.membership import (
    delete_group_with_members,
    drop_group_from_keys,
    forget_account,
    groups_held,
    groups_held_by,
    linked_providers,
    sync_account_groups_for_membership_change,
)
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.auth.reauth import grant_target
from dfe_engine.auth.scim_mapping import (
    SCIM_SOURCE_PROVIDER,
    account_to_scim_user,
    active_flag,
    asks_only_to_disable,
    generate_provisioning_password,
    group_to_scim_group,
    holds_active,
    kept_text,
    may_mean_active,
    names_active,
    names_user_schema,
    patched_identity,
    provisioned_email,
    scim_group_to_group_fields,
    scim_user_to_account_fields,
    take_emails,
    usable_email,
)
from dfe_engine.governance.ch import request_ch_rbac_reconcile
from dfe_engine.names import (
    MAX_NAME_LENGTH,
    InvalidNameError,
    ascii_fold,
    validate_store_name,
)

router = APIRouter(prefix="/scim/v2", tags=["SCIM"], dependencies=[Depends(accept_connector_key)])

SCIM_MEDIA_TYPE = "application/scim+json"

# Where this router is mounted (v1_router "/v1" under app "/api"). Used to build
# absolute meta.location URLs, and by the error handlers to tell a SCIM request
# from a native one. Kept as a constant so a resource's self-link is stable.
# Adjust here if the mount point ever moves.
SCIM_ROOT = "/api/v1/scim/v2"

# members[value eq "alice"] -> "alice" (the value-path filter IdPs use on remove)
_MEMBER_FILTER_RE = re.compile(r'value\s+eq\s+"([^"]+)"', re.IGNORECASE)
# One term of a list filter: userName eq "alice", or members[value eq "alice"]. Case folding
# is ASCII-only, so a lookalike such as U+017F for "s" cannot spell a keyword.
_EQ_FILTER_RE = re.compile(r'^\s*(\w+)\s+eq\s+"([^"]+)"\s*$', re.IGNORECASE | re.ASCII)
_MEMBER_TERM_RE = re.compile(
    r'^\s*members\[\s*value\s+eq\s+"([^"]+)"\s*\]\s*$', re.IGNORECASE | re.ASCII
)


def _is_connector(user: CurrentUser) -> bool:
    """Whether the caller is an API key, which an IdP's connector signs in with, rather than a person."""
    return user.user_id.startswith(API_KEY_SUBJECT_PREFIX)


# -- Response / error helpers ---------------------------------


def _location(request: Request, kind: str, rid: str) -> str:
    """Absolute self-link for a SCIM resource (``meta.location``)."""
    return f"{str(request.base_url).rstrip('/')}{SCIM_ROOT}/{kind}/{quote(rid, safe='')}"


def _scim_json(model, status_code: int, request: Request | None = None) -> JSONResponse:
    """Serialise a SCIM model in a response context and return scim+json."""
    payload = model.model_dump(scim_ctx=Context.RESOURCE_QUERY_RESPONSE)
    headers = {}
    if request is not None and getattr(model, "meta", None) and model.meta.location:
        headers["Location"] = model.meta.location
    return JSONResponse(
        content=payload,
        status_code=status_code,
        media_type=SCIM_MEDIA_TYPE,
        headers=headers,
    )


def scim_error(status_code: int, detail: str, scim_type: str | None = None) -> JSONResponse:
    """Return an RFC 7644 SCIM error envelope.

    Public because the app-level exception handlers answer a SCIM request in this
    envelope rather than the native one.
    """
    # A detail can repeat a name the body sent, and a lone surrogate in one has no UTF-8 form.
    detail = detail.encode("utf-8", "backslashreplace").decode("utf-8")
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    err = Error(status=status_code, detail=detail, scim_type=scim_type)  # ty: ignore[missing-argument]
    return JSONResponse(
        content=err.model_dump(),
        status_code=status_code,
        media_type=SCIM_MEDIA_TYPE,
    )


def _user_exists(user_name: str) -> JSONResponse:
    """The 409 a write answers when an account already holds the ``userName`` *user_name*."""
    return scim_error(409, f"User '{user_name}' already exists", "uniqueness")


def _invalid_body(kind: str, exc: Exception) -> JSONResponse:
    """Answer a body that failed validation, naming what failed but no value it carried.

    ``str()`` of a pydantic ``ValidationError`` repeats the input, which for a
    model-level error is the whole request, password included. The detail is built
    from the error locations and messages only. Anything else scim2_models raises on
    a malformed body is its own internal failure, so it gets a fixed message.
    """
    if not isinstance(exc, ValidationError):
        return scim_error(
            400, f"Invalid {kind}: the body does not match the {kind} schema", "invalidValue"
        )
    problems = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        where = ".".join(str(part) for part in err["loc"])
        problems.append(f"{where}: {err['msg']}" if where else err["msg"])
    return scim_error(400, f"Invalid {kind}: {'; '.join(problems)}", "invalidValue")


async def _parse_body(request: Request):
    """Read and JSON-decode the request body, or None on malformed JSON."""
    try:
        body = json.loads(await request.body(), object_pairs_hook=_keep_conflicting_active)
    except Exception:
        return None
    schemas = body.get("schemas") if isinstance(body, dict) else None
    for core in (ScimUser.__schema__, ScimGroup.__schema__):
        # Entra lists extension schemas, which scim2_models refuses. Nothing here reads them.
        if isinstance(schemas, list) and core in schemas:
            body["schemas"] = [core]
    return body


def _keep_conflicting_active(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object as a dict, with ``active`` values that disagree kept as a list, which :func:`active_flag` refuses.

    A plain decode keeps the last of a repeated key, so a disable sent beside an enable would be lost.
    """
    body = dict(pairs)
    named = [(name, value) for name, value in pairs if names_active(name)]
    if len({str(value).lower() for _name, value in named}) > 1:
        body[named[-1][0]] = [value for _name, value in named]
    return body


def _named_active(values: object) -> list[bool]:
    """Each ``active`` a SCIM User body or a pathless PATCH value names, read by :func:`active_flag`.

    Raises:
        ValueError: One is neither true nor false, or a name could be an attempt at ``active``.
    """
    if not isinstance(values, dict):
        return []
    unclear = [
        name
        for name, value in values.items()
        if may_mean_active(name) or (names_user_schema(name) and holds_active(value))
    ]
    if unclear:
        raise ValueError(f"{unclear[0]} is not supported: send active as a top-level attribute")
    return [active_flag(value) for name, value in values.items() if names_active(name)]


async def _named_in_body(*, field: str, request: Request) -> str:
    """The *field* a SCIM create body names, or empty when the body names none."""
    body = await _parse_body(request)
    return str(body.get(field) or "") if isinstance(body, dict) else ""


def _filter_terms(raw: str) -> dict[str, str] | None:
    """Map each ``eq`` term of an ``and`` filter to its value, or None for any other form."""
    terms: dict[str, str] = {}
    for part in re.split(r"\s+and\s+", raw, flags=re.IGNORECASE | re.ASCII):
        if eq := _EQ_FILTER_RE.match(part):
            attr, value = eq.group(1).lower(), eq.group(2)
        elif member := _MEMBER_TERM_RE.match(part):
            attr, value = "members[value]", member.group(1)
        else:
            return None
        if attr in terms:
            return None
        terms[attr] = value
    return terms


type _Forms[T] = dict[frozenset[str], Callable[[T, dict[str, str]], bool]]


def _filtered[T](request: Request, items: list[T], forms: _Forms[T]) -> list[T] | JSONResponse:
    """Narrow *items* by a filter whose attributes are exactly one of *forms*, or refuse it.

    An empty or absent filter lists everything. Any other filter answered with the whole list
    lets an IdP matching on another attribute link the wrong resource (RFC 7644 3.4.2.2).
    """
    raws = request.query_params.getlist("filter")
    if not any(raws):
        return items
    terms = _filter_terms(raws[0]) if len(raws) == 1 else None
    match = forms.get(frozenset(terms)) if terms else None
    if terms is None or match is None:
        return scim_error(400, "This filter form is not supported", "invalidFilter")
    return [item for item in items if match(item, terms)]


# The forms each list honours. userName and displayName are caseExact false (RFC 7643 8.7.1).
_USER_FILTERS: _Forms = {
    frozenset({"username"}): lambda a, t: (
        ascii_fold(a.provisioned_name) == ascii_fold(t["username"])
    ),
    frozenset({"externalid"}): lambda a, t: a.external_id == t["externalid"],
}
_GROUP_FILTERS: _Forms = {
    frozenset({"displayname"}): lambda g, t: ascii_fold(g.name) == ascii_fold(t["displayname"]),
    frozenset({"id"}): lambda g, t: g.name == t["id"],
    frozenset({"id", "members[value]"}): lambda g, t: (
        g.name == t["id"] and t["members[value]"] in g.members
    ),
}


def _stored_user(*, store: AccountStore, user_id: str) -> Account | None:
    """The account stored as *user_id*, or None for a link record, which belongs to the account it links to."""
    account = store.get(user_id)
    return None if (account is None) or (account.is_link_record) else account


def _user_name_taken(*, excluding: str = "", store: AccountStore, user_name: str) -> bool:
    """Whether an account other than *excluding* has the ``userName`` *user_name*, or it is a recovery credential's.

    Raises:
        AccountFileError: The account stored under a name made from *user_name* does not load, so whose it is can't be told.
    """
    if store.protected.matching(user_name) is not None:
        return True
    held = {
        ascii_fold(account.provisioned_name)
        for account in store.scan(skip_unreadable=True)
        if account.username != excluding and not account.is_link_record
    }
    if ascii_fold(user_name) in held:
        return True
    for name in _account_names(store=store, user_name=user_name):
        stored = store.stored_name(name)
        if stored is not None:
            store.get(stored)
    return False


def _account_names(*, store: AccountStore, user_name: str) -> list[str]:
    """The names an account for *user_name* may be stored under, in order: its folded form, then that with a hash of it."""
    stem = JitProvisioner.sanitise_username(user_name)
    digest = hashlib.sha256(ascii_fold(user_name)).hexdigest()[:8]
    hashed = f"{stem[: MAX_NAME_LENGTH - len(digest) - 1]}-{digest}"
    unusable = store.protected.matching(stem) is not None
    # A name ending in -deleted reads as a soft-deleted account's.
    return [hashed] if unusable or stem.endswith("-deleted") else [stem, hashed]


def _email_fields(*, address: str, store: AccountStore, username: str) -> dict[str, object]:
    """The email fields a SCIM *address* gives *username*, vouched for unless another account a sign-in could link to holds it."""
    email = usable_email(address)
    if address and not email:
        reason = "the address isn't valid or its domain is special-use"
        logger.warning("SCIM sent an email that can't be stored", account=username, reason=reason)
    holders = link_candidates(
        accounts=store.scan(skip_unreadable=True), email=email, protected=store.protected.usernames
    )
    others = [holder.username for holder in holders if holder.username != username]
    if email:
        # A damaged account that still shows this address holds it once it is restored.
        others += [
            name
            for name, held in store.damaged().items()
            if ascii_fold(held.strip()) == ascii_fold(email)
            and not store.protected.is_protected(name)
        ]
    if others:
        logger.warning(
            "SCIM sent an email another account holds. Sign-ins with it go to that account until "
            "the address is off it and SCIM sends it again",
            account=username,
            held_by=others,
        )
    return {"email": email, "email_verified": not others if email else None}


def _identity_changes(
    *,
    account: Account,
    bindings: dict[str, str],
    disables: bool,
    store: AccountStore,
    updates: dict[str, str],
) -> dict[str, object] | JSONResponse:
    """The fields *updates* (:func:`patched_identity`) change on *account*, or the refusal.

    A recovery credential keeps its ``userName`` and email, and an account another provider owns its email.
    """
    username = account.username
    owners = {"", *linked_providers([SCIM_SOURCE_PROVIDER], bindings)}
    if account.source_provider not in owners:
        updates = {name: value for name, value in updates.items() if name != "email"}
    current = {"scim_user_name": account.provisioned_name, "email": account.email}
    fields: dict[str, object] = {k: v for k, v in updates.items() if v != current.get(k)}
    if store.protected.is_protected(username) and current.keys() & fields.keys():
        detail = f"'{username}' is a recovery credential: SCIM can't change its userName or email"
        return scim_error(403, detail, "mutability")
    user_name = str(fields.get("scim_user_name", ""))
    if user_name and _user_name_taken(excluding=username, store=store, user_name=user_name):
        if not disables:
            return _user_exists(user_name)
        # A disable goes through and the account keeps its userName.
        del fields["scim_user_name"]
    if "email" in updates and not store.protected.is_protected(username):
        fields |= _email_fields(address=updates["email"], store=store, username=username)
    return {name: value for name, value in fields.items() if getattr(account, name) != value}


def _write_user(
    *, account: Account, admin_id: str, enabled: bool | None, request: Request, updates: dict
) -> Account | JSONResponse:
    """Write what a PUT or PATCH changes on *account* in one write, audit it and return the account, or the refusal.

    A disable goes through without the changes that can't be made.
    """
    store = request.app.state.account_store
    username = account.username
    try:
        changes = _identity_changes(
            account=account,
            bindings=provider_bindings(request),
            disables=enabled is False,
            store=store,
            updates=updates,
        )
    except Exception as exc:
        if enabled is not False:
            raise
        logger.warning(_DISABLED_ALONE, account=username, error=type(exc).__name__)
        changes = {}
    if isinstance(changes, JSONResponse):
        return changes
    state = {} if enabled is None else {"enabled": enabled}
    if not changes and not state:
        return account
    stored = store.update(username, **changes, **state)
    audit_account_change(
        admin_id, username, "updated", _audit_details(fields=[*state, *sorted(changes)], **state)
    )
    return stored


_DISABLED_ALONE = "SCIM sent a disable beside a change it can't make"


def _refused_state(
    *, account: Account, enabled: bool | None, request: Request, user
) -> JSONResponse | None:
    """The refusal of a PUT or PATCH that gives *account* the state *enabled*, or None when it may."""
    from dfe_engine.auth import admin_retirement

    store = request.app.state.account_store
    username = account.username
    # Recovery credentials before self-deactivate: admin/breakglass stay mutability 403.
    if enabled is False:
        store.protected.check_account_update(username, {"enabled": False}, account.groups)
        if username == user.user_id:
            return scim_error(403, "Cannot deactivate your own account")
    if admin_retirement.locks_out_last_admin(
        account,
        store,
        request.app.state.group_store,
        bindings=provider_bindings(request),
        enabled=enabled,
    ):
        return scim_error(
            409,
            (
                f"Cannot deactivate '{username}': it is the last usable account "
                "other than break-glass with the system admin role"
            ),
        )
    return None


def _replacement(body: Any) -> tuple[dict[str, object], str | None] | JSONResponse:
    """The account fields a PUT *body* holds and its address, None when it names no ``emails``, or the refusal."""
    try:
        _named_active(body)
        emails = take_emails(body)
        address = provisioned_email(emails) or ""
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")
    try:
        inbound = ScimUser.model_validate(body, scim_ctx=Context.RESOURCE_REPLACEMENT_REQUEST)
    except Exception as exc:
        return _invalid_body("User", exc)
    try:
        fields = scim_user_to_account_fields(inbound)
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")
    return fields, None if emails is None else address


def _patched(body: Any) -> tuple[bool | None, dict[str, str], bool] | JSONResponse:
    """The state and fields a PATCH *body* gives a user, and whether a disable leaves some out, or the refusal."""
    try:
        patch = PatchOp[ScimUser].model_validate(body, scim_ctx=Context.RESOURCE_PATCH_REQUEST)
    except Exception as exc:
        return _invalid_body("PatchOp", exc)

    enabled: bool | None = None
    identity: dict[str, str] = {}
    unusable = ""
    for op in patch.operations or []:
        # op.path may be a typed ``Path`` object. Coerce to a plain string.
        path = str(op.path or "")
        whole_user = path == "" or names_user_schema(path)
        removes = _op_kind(op) == "remove"
        if removes and (names_active(path) or (whole_user and holds_active(op.value))):
            return scim_error(400, "active can't be removed: replace it with false", "mutability")
        try:
            if names_active(path):
                enabled = active_flag(op.value)
            elif whole_user and (named := _named_active(op.value)):
                enabled = named[-1]
        except ValueError as exc:
            return scim_error(400, str(exc), "invalidValue")
        try:
            identity |= patched_identity(path, op.value, op=_op_kind(op))
        except ValueError as exc:
            unusable = unusable or str(exc)
        if path == "" and not isinstance(op.value, dict):
            return scim_error(400, "An operation with no path needs an object value", "noTarget")
        unread = names_user_schema(path) and not isinstance(op.value, dict)
        if may_mean_active(path) or (unread and holds_active(op.value)):
            return scim_error(400, f"The path {path!r} is not supported", "invalidPath")
        # A 400 for any other attribute could stop the IdP provisioning altogether.
    if unusable and enabled is not False:
        return scim_error(400, unusable, "invalidValue")
    return enabled, identity, bool(unusable)


def _page_params(request: Request) -> tuple[int, int]:
    """Return 1-based ``(start_index, count)`` from query params (SCIM defaults)."""
    try:
        start_index = max(1, int(request.query_params.get("startIndex", "1")))
    except ValueError:
        start_index = 1
    count_raw = request.query_params.get("count")
    try:
        count = int(count_raw) if count_raw is not None else 100
    except ValueError:
        count = 100
    return start_index, max(0, count)


def _audit_details(**fields) -> dict:
    """Audit-event details for a SCIM write, marked so an IdP push reads apart from an admin's."""
    return {"via": "scim", **fields}


def _refuse_identifier_collision(
    *, name: str, source_id: str, store, target: str
) -> JSONResponse | None:
    """Refuse a displayName that is another group's provider id or an externalId that is another group's name (:func:`identifier_holder`). Pass empty for the one the write leaves alone."""
    holder = identifier_holder(exclude=target, groups=store.list(), name=name, source_id=source_id)
    if holder is None:
        return None
    if name and holder.source_id == name:
        detail = f"displayName {name!r} is already another group's provider id"
    else:
        detail = f"externalId {source_id!r} is already another group's name"
    return scim_error(detail=detail, scim_type="uniqueness", status_code=409)


def _refuse_taken_provider_id(store, source_id: str, name: str) -> JSONResponse | None:
    """Refuse an externalId another group already carries (:func:`source_id_holder`)."""
    if source_id_holder(groups=store.list(), name=name, source_id=source_id) is None:
        return None
    return scim_error(
        409, f"externalId '{source_id}' is already another group's provider id", "uniqueness"
    )


def _scim_may_move_link(group: Group, stamp: str, request: Request) -> bool:
    """Whether a SCIM write stamped *stamp* may set, change or clear *group*'s provider id.

    An unlinked group takes SCIM's stamp with the id. A linked one moves only when its
    provider is SCIM's own stamp or one ``auth.source_provider_bindings`` joins to it,
    the providers a SCIM account's membership resolves through
    (:func:`~dfe_engine.auth.membership.linked_providers`).
    """
    if not group.source_provider:
        return True
    return group.source_provider in linked_providers([stamp], provider_bindings(request))


def _scim_last_admin_group_change(
    request: Request, *, group_name: str, after: Group | None
) -> JSONResponse | None:
    """Refuse replacing *group_name* with *after* (None deletes it) when that leaves no usable system admin."""
    from dfe_engine.auth import admin_retirement

    if not admin_retirement.locks_out_last_admin_by_group_change(
        request.app.state.account_store,
        request.app.state.group_store,
        bindings=provider_bindings(request),
        group_name=group_name,
        after=after,
    ):
        return None
    return scim_error(
        409,
        f"Cannot change '{group_name}': it would leave no usable system admin "
        "other than break-glass",
        "mutability",
    )


def _scim_last_admin_member_removals(
    request: Request, *, group_name: str, removed: set[str] | list[str]
) -> JSONResponse | None:
    """Refuse a membership write that would leave no usable system admin."""
    from dfe_engine.auth import admin_retirement

    dropped = sorted({name for name in removed if name})
    if not dropped:
        return None
    if not admin_retirement.locks_out_last_admin_by_member_removals(
        request.app.state.account_store,
        request.app.state.group_store,
        bindings=provider_bindings(request),
        group_name=group_name,
        removed=dropped,
    ):
        return None
    return scim_error(
        409,
        f"Cannot remove the last usable system admin other than break-glass from '{group_name}'",
        "mutability",
    )


# -- /Users ---------------------------------------------------


async def require_new_scim_group_reauth(
    request: Request, user: CurrentUser, reauth: ReauthGrant = ""
) -> None:
    """FastAPI dependency: the caller's re-auth grant for the group a SCIM create names."""
    name = await _named_in_body(field="displayName", request=request)
    target = grant_target(kind="group", name=name)
    refuse_without_grant(reauth=reauth, request=request, target=target, user=user)


async def require_new_scim_user_reauth(
    request: Request, user: CurrentUser, reauth: ReauthGrant = ""
) -> None:
    """FastAPI dependency: the caller's re-auth grant for the account a SCIM create names."""
    name = await _named_in_body(field="userName", request=request)
    refuse_without_grant(reauth=reauth, request=request, target=name, user=user)


@router.get(
    "/Users",
    dependencies=[Depends(require_platform_action(scopes_dict["account_read"]))],
)
async def list_users(user: CurrentUser, request: Request) -> Response:
    """List users (SCIM ListResponse). Supports ``userName eq``, ``externalId eq`` + paging."""
    store = request.app.state.account_store
    group_store = request.app.state.group_store
    users = [a for a in store.scan(skip_unreadable=True) if not a.is_link_record]
    accounts = _filtered(request, users, _USER_FILTERS)
    if isinstance(accounts, JSONResponse):
        return accounts

    start_index, count = _page_params(request)
    total = len(accounts)
    window = accounts[start_index - 1 : start_index - 1 + count] if count else []

    groups = group_store.list()
    bindings = provider_bindings(request)
    resources = [
        account_to_scim_user(
            a,
            groups=groups_held(a, groups, bindings=bindings),
            location=_location(request, "Users", a.username),
        )
        for a in window
    ]
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    lr = ListResponse[ScimUser](  # ty: ignore[missing-argument]
        total_results=total,
        start_index=start_index,
        items_per_page=len(resources),
        resources=resources or None,
    )
    return JSONResponse(
        content=lr.model_dump(scim_ctx=Context.RESOURCE_QUERY_RESPONSE),
        media_type=SCIM_MEDIA_TYPE,
    )


@router.get(
    "/Users/{user_id}",
    dependencies=[Depends(require_platform_action(scopes_dict["account_read"]))],
)
async def get_user(user_id: str, user: CurrentUser, request: Request) -> Response:
    """Fetch a single user by id (username)."""
    store = request.app.state.account_store
    group_store = request.app.state.group_store
    account = _stored_user(store=store, user_id=user_id)
    if account is None:
        return scim_error(404, f"User '{user_id}' not found")
    groups = groups_held(account, group_store.list(), bindings=provider_bindings(request))
    scim_user = account_to_scim_user(
        account, groups=groups, location=_location(request, "Users", user_id)
    )
    return _scim_json(scim_user, 200, request)


@router.post(
    "/Users",
    dependencies=[
        Depends(require_platform_action(scopes_dict["account_write"])),
        Depends(require_new_scim_user_reauth),
    ],
)
async def create_user(user: CurrentUser, request: Request) -> Response:
    """Provision a user. IdP-owned. Local password is randomised when omitted.

    A password under the length floor every other route holds is treated as omitted,
    because Okta sends a short placeholder even with password sync off.
    """
    body = await _parse_body(request)
    if body is None:
        return scim_error(400, "Malformed JSON body", "invalidSyntax")
    try:
        _named_active(body)
        address = provisioned_email(take_emails(body)) or ""
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")
    try:
        inbound = ScimUser.model_validate(body, scim_ctx=Context.RESOURCE_CREATION_REQUEST)
    except Exception as exc:
        return _invalid_body("User", exc)
    if not inbound.user_name:
        return scim_error(400, "userName is required", "invalidValue")
    try:
        fields = scim_user_to_account_fields(inbound)
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")

    store = request.app.state.account_store
    user_name = inbound.user_name
    if _user_name_taken(store=store, user_name=user_name):
        return _user_exists(user_name)

    password = str(fields.get("password", ""))
    unstored = bool(password) and below_floor(password)
    password = generate_provisioning_password() if below_floor(password) else password
    groups = request.app.state.group_store.list()
    created = None
    for name in _account_names(store=store, user_name=user_name):
        if store.taken_name(name) is None:
            # A group can list a name before any account has it, and the account then holds its roles.
            held = groups_held_by(name, [], "", groups, bindings={})
            check_group_changes(
                after=[group.name for group in held],
                before=(),
                groups=groups,
                provider_acts=_is_connector(user),
                request=request,
                user=user,
            )
            # Off the event loop, ahead of the create, which would clear them on it.
            if store.deletes.claimed({name}):
                await run_blocking(functools.partial(store.claim, {name}))
            try:
                # One write, so a crash leaves no half-made account.
                created = store.create(
                    name,
                    password,
                    enabled=bool(fields["enabled"]),
                    external_id=str(fields["external_id"]),
                    scim_user_name=user_name,
                    source_provider=str(fields["source_provider"]),
                    **_email_fields(address=address, store=store, username=name),
                )
                break
            except AccountExistsError:
                pass
            except ValueError as exc:
                # A userName no account can have, or a password the hash refuses.
                return scim_error(400, str(exc), "invalidValue")
        # Another replica can provision this user after the lookup above.
        if _user_name_taken(store=store, user_name=user_name):
            break
    if created is None:
        return _user_exists(user_name)
    username = created.username
    details = _audit_details(enabled=bool(fields["enabled"]))
    if unstored:
        # A field named for a credential is redacted, and this one says why.
        details["ignored"] = "sent password not stored: under the minimum length"
        logger.warning(
            "SCIM sent a password under the minimum length, not stored", account=username
        )
    audit_account_change(user.user_id, username, "created", details)
    scim_user = account_to_scim_user(
        created, groups=[], location=_location(request, "Users", username)
    )
    return _scim_json(scim_user, 201, request)


@router.put(
    "/Users/{user_id}",
    dependencies=[
        Depends(require_platform_action(scopes_dict["account_write"])),
        Depends(require_scim_user_reauth),
    ],
)
async def replace_user(user_id: str, user: CurrentUser, request: Request) -> Response:
    """Replace a user's writable attributes (SCIM PUT). One the body leaves out is cleared."""
    body = await _parse_body(request)
    if body is None:
        return scim_error(400, "Malformed JSON body", "invalidSyntax")
    store = request.app.state.account_store
    group_store = request.app.state.group_store
    existing = _stored_user(store=store, user_id=user_id)
    if existing is None:
        return scim_error(404, f"User '{user_id}' not found")
    read = _replacement(body)
    if isinstance(read, JSONResponse):
        if not asks_only_to_disable(body):
            return read
        logger.warning(_DISABLED_ALONE, account=user_id)
        enabled, updates = False, {}
    else:
        fields, address = read
        enabled = bool(fields["enabled"])
        if address is None and store.protected.is_protected(user_id):
            address = existing.email
        updates = {
            "scim_user_name": fields["scim_user_name"] or existing.provisioned_name,
            "external_id": fields["external_id"],
            "email": address or "",
        }
    refused = _refused_state(account=existing, enabled=enabled, request=request, user=user)
    if refused is not None:
        return refused
    listed = group_store.list()
    account = _write_user(
        account=existing,
        admin_id=user.user_id,
        enabled=enabled,
        request=request,
        updates=updates,
    )
    if isinstance(account, JSONResponse):
        return account
    groups = groups_held(account, listed, bindings=provider_bindings(request))
    scim_user = account_to_scim_user(
        account, groups=groups, location=_location(request, "Users", user_id)
    )
    return _scim_json(scim_user, 200, request)


@router.patch(
    "/Users/{user_id}",
    dependencies=[
        Depends(require_platform_action(scopes_dict["account_write"])),
        Depends(require_scim_user_reauth),
    ],
)
async def patch_user(user_id: str, user: CurrentUser, request: Request) -> Response:
    """Apply a PatchOp to ``active``, ``userName``, ``externalId`` and ``emails``. Other attributes are ignored."""
    body = await _parse_body(request)
    if body is None:
        return scim_error(400, "Malformed JSON body", "invalidSyntax")
    store = request.app.state.account_store
    group_store = request.app.state.group_store
    existing = _stored_user(store=store, user_id=user_id)
    if existing is None:
        return scim_error(404, f"User '{user_id}' not found")
    read = _patched(body)
    if isinstance(read, JSONResponse):
        if not asks_only_to_disable(body):
            return read
        read = (False, {}, True)
    enabled, updates, partly = read
    if partly:
        logger.warning(_DISABLED_ALONE, account=user_id)
    refused = _refused_state(account=existing, enabled=enabled, request=request, user=user)
    if refused is not None:
        return refused
    listed = group_store.list()
    account = _write_user(
        account=existing,
        admin_id=user.user_id,
        enabled=enabled,
        request=request,
        updates=updates,
    )
    if isinstance(account, JSONResponse):
        return account
    groups = groups_held(account, listed, bindings=provider_bindings(request))
    scim_user = account_to_scim_user(
        account, groups=groups, location=_location(request, "Users", user_id)
    )
    return _scim_json(scim_user, 200, request)


@router.delete(
    "/Users/{user_id}",
    dependencies=[
        Depends(require_platform_action(scopes_dict["account_write"])),
        Depends(require_scim_user_reauth),
    ],
)
async def delete_user(user_id: str, user: CurrentUser, request: Request) -> Response:
    """Delete a user (SCIM 204)."""
    from dfe_engine.auth import admin_retirement

    store = request.app.state.account_store
    group_store = request.app.state.group_store
    existing = _stored_user(store=store, user_id=user_id)
    if existing is None:
        return scim_error(404, f"User '{user_id}' not found")
    if is_own_account(request=request, user=user, username=user_id):
        return scim_error(403, "Cannot delete your own account")
    # Deleting a user takes it out of every group it holds, so it needs their roles.
    groups = group_store.list()
    bindings = provider_bindings(request)
    held = groups_held(existing, groups, bindings=bindings)
    check_group_changes(after=(), before=held, groups=groups, request=request, user=user)
    store.protected.check_account_delete(user_id)
    if admin_retirement.locks_out_last_admin(
        existing, store, group_store, bindings=bindings, enabled=False
    ):
        return scim_error(
            409,
            (
                f"Cannot delete '{user_id}': it is the last usable account "
                "other than break-glass with the system admin role"
            ),
        )
    store.delete(
        user_id,
        around_unlink=functools.partial(
            forget_account,
            group_store,
            user_id,
            attributes=request.app.state.account_sensitive_attributes,
        ),
    )
    try:
        delete_link_records(store, existing)
    except (AccountFileError, OSError) as exc:
        # A sign-in drops a record whose account is gone.
        logger.warning(
            "A deleted account's link records are still stored",
            account=user_id,
            error=type(exc).__name__,
        )
    audit_account_change(user.user_id, user_id, "deleted", _audit_details(groups=held))
    return Response(status_code=204)


# -- /Groups --------------------------------------------------


def _mirror_members(
    *, added: Collection[str], group_id: str, removed: Collection[str], store: AccountStore
) -> None:
    """Write a stored membership change onto the members' own accounts.

    An account it can't be written on is logged, since roles follow the group's own list.
    """
    for username in [*added, *removed]:
        try:
            sync_account_groups_for_membership_change(
                store,
                group_id,
                added=[username] if username in added else [],
                removed=[username] if username in removed else [],
            )
        except (AccountFileError, KeyError, OSError) as exc:
            logger.warning(
                "A membership change is not on the member's account",
                account=username,
                error=type(exc).__name__,
                group=group_id,
            )


@router.get(
    "/Groups",
    dependencies=[Depends(require_platform_action(scopes_dict["group_read"]))],
)
async def list_groups(user: CurrentUser, request: Request) -> Response:
    """List groups (SCIM ListResponse). Supports ``displayName eq``, ``id eq`` + paging.

    ``id eq`` may add ``and members[value eq]``, which lists the group only for a member.
    """
    store = request.app.state.group_store
    groups = _filtered(request, store.list(), _GROUP_FILTERS)
    if isinstance(groups, JSONResponse):
        return groups

    start_index, count = _page_params(request)
    total = len(groups)
    window = groups[start_index - 1 : start_index - 1 + count] if count else []

    resources = [
        group_to_scim_group(g, location=_location(request, "Groups", g.name)) for g in window
    ]
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    lr = ListResponse[ScimGroup](  # ty: ignore[missing-argument]
        total_results=total,
        start_index=start_index,
        items_per_page=len(resources),
        resources=resources or None,
    )
    return JSONResponse(
        content=lr.model_dump(scim_ctx=Context.RESOURCE_QUERY_RESPONSE),
        media_type=SCIM_MEDIA_TYPE,
    )


@router.get(
    "/Groups/{group_id}",
    dependencies=[Depends(require_platform_action(scopes_dict["group_read"]))],
)
async def get_group(group_id: str, user: CurrentUser, request: Request) -> Response:
    """Fetch a single group by id (name)."""
    store = request.app.state.group_store
    group = store.get(group_id)
    if group is None:
        return scim_error(404, f"Group '{group_id}' not found")
    return _scim_json(
        group_to_scim_group(group, location=_location(request, "Groups", group_id)), 200, request
    )


@router.post(
    "/Groups",
    dependencies=[
        Depends(require_platform_action(scopes_dict["group_write"])),
        Depends(require_new_scim_group_reauth),
    ],
)
async def create_group(user: CurrentUser, request: Request) -> Response:
    """Provision a group with its member set (member Account.groups kept in sync)."""
    body = await _parse_body(request)
    if body is None:
        return scim_error(400, "Malformed JSON body", "invalidSyntax")
    try:
        inbound = ScimGroup.model_validate(body, scim_ctx=Context.RESOURCE_CREATION_REQUEST)
    except Exception as exc:
        return _invalid_body("Group", exc)
    if not inbound.display_name:
        return scim_error(400, "displayName is required", "invalidValue")

    store = request.app.state.group_store
    account_store = request.app.state.account_store
    try:
        fields = scim_group_to_group_fields(inbound)
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")
    name = str(fields["name"])
    try:
        validate_store_name(name)
    except InvalidNameError as exc:
        return scim_error(400, f"displayName: {exc}", "invalidValue")
    members = list(fields["members"])
    taken = _refuse_taken_provider_id(store, str(fields["source_id"]), name)
    if taken is not None:
        return taken
    collision = _refuse_identifier_collision(
        name=name, source_id=str(fields["source_id"]), store=store, target=name
    )
    if collision is not None:
        return collision
    refusal = org_role_refusal(group=Group(name=name), members=members, request=request)
    if refusal is not None:
        return scim_error(400, refusal, "invalidValue")
    # Off the event loop, ahead of the create, which would clear them on it.
    if store.deletes.claimed({name}):
        await run_blocking(functools.partial(store.finish_delete, name))
    # create() decides, not get(): get() reports a stored group that does not load as absent.
    try:
        group = store.create(name, roles=[], description="", members=members)
    except GroupExistsError:
        return scim_error(409, f"Group '{name}' already exists", "uniqueness")
    store.update(name, source_id=fields["source_id"], source_provider=fields["source_provider"])
    request_ch_rbac_reconcile(request.app.state)
    _mirror_members(added=group.members, group_id=name, removed=(), store=account_store)
    group = store.get(name)
    details = _audit_details(roles=group.roles, scope=group.scope, members=group.members)
    audit_group_change(user.user_id, name, "created", details)
    return _scim_json(
        group_to_scim_group(group, location=_location(request, "Groups", name)), 201, request
    )


@router.put(
    "/Groups/{group_id}",
    dependencies=[
        Depends(require_platform_action(scopes_dict["group_write"])),
        Depends(require_scim_group_reauth),
    ],
)
async def replace_group(group_id: str, user: CurrentUser, request: Request) -> Response:
    """Replace a group's member set (SCIM PUT)."""
    body = await _parse_body(request)
    if body is None:
        return scim_error(400, "Malformed JSON body", "invalidSyntax")
    store = request.app.state.group_store
    account_store = request.app.state.account_store
    existing = store.get(group_id)
    if existing is None:
        return scim_error(404, f"Group '{group_id}' not found")
    try:
        inbound = ScimGroup.model_validate(body, scim_ctx=Context.RESOURCE_REPLACEMENT_REQUEST)
    except Exception as exc:
        return _invalid_body("Group", exc)

    try:
        fields = scim_group_to_group_fields(inbound)
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")
    new_members = list(fields["members"])
    old = set(existing.members)
    new = set(new_members)
    moves_link = fields["source_id"] != existing.source_id
    # An IdP login resolves a group by its provider id, so moving the id moves the roles.
    if old != new or moves_link:
        check_role_assignment(request, user, existing.roles, scope_of(existing))
    gives_group = (bool(new - old)) or ((moves_link) and (bool(fields["source_id"])))
    if gives_group and not _is_connector(user):
        check_group_reach(group=existing, request=request, user=user)
    # Recovery credentials before last-admin: a drop of admin/breakglass is 403, not 409.
    store.protected.check_members_replaced(group_id, existing.members, new_members)
    if moves_link:
        if not _scim_may_move_link(existing, str(fields["source_provider"]), request):
            return scim_error(
                400,
                "externalId cannot change: the group is linked through an identity "
                "provider SCIM is not bound to",
                "mutability",
            )
        taken = _refuse_taken_provider_id(store, str(fields["source_id"]), group_id)
        if taken is not None:
            return taken
        collision = _refuse_identifier_collision(
            name="", source_id=str(fields["source_id"]), store=store, target=group_id
        )
        if collision is not None:
            return collision
    # A link names its provider: an id set on an unlinked group takes SCIM's, a linked one keeps its own.
    provider = existing.source_provider
    if fields["source_id"] and not provider:
        provider = fields["source_provider"]
    stored = existing.model_copy(
        update={"source_id": fields["source_id"], "source_provider": provider}
    )
    last_admin = _scim_last_admin_group_change(
        request, group_name=group_id, after=stored.model_copy(update={"members": new_members})
    )
    if last_admin is not None:
        return last_admin
    linked = org_link_holders(group=stored, request=request) if moves_link else []
    refusal = org_role_refusal(group=stored, members=[*(new - old), *linked], request=request)
    if refusal is not None:
        return scim_error(400, refusal, "invalidValue")
    store.update(
        group_id,
        members=new_members,
        source_id=fields["source_id"],
        source_provider=provider,
    )
    _mirror_members(added=new - old, group_id=group_id, removed=old - new, store=account_store)
    details = _audit_details(
        fields=["members", "source_id"], added=sorted(new - old), removed=sorted(old - new)
    )
    audit_group_change(user.user_id, group_id, "updated", details)
    group = store.get(group_id)
    return _scim_json(
        group_to_scim_group(group, location=_location(request, "Groups", group_id)), 200, request
    )


@router.patch(
    "/Groups/{group_id}",
    dependencies=[
        Depends(require_platform_action(scopes_dict["group_write"])),
        Depends(require_scim_group_reauth),
    ],
)
async def patch_group(group_id: str, user: CurrentUser, request: Request) -> Response:
    """Apply a PatchOp on group membership (add/remove/replace members)."""
    body = await _parse_body(request)
    if body is None:
        return scim_error(400, "Malformed JSON body", "invalidSyntax")
    store = request.app.state.group_store
    account_store = request.app.state.account_store
    group = store.get(group_id)
    if group is None:
        return scim_error(404, f"Group '{group_id}' not found")
    try:
        patch = PatchOp[ScimGroup].model_validate(body, scim_ctx=Context.RESOURCE_PATCH_REQUEST)
    except Exception as exc:
        return _invalid_body("PatchOp", exc)

    try:
        members = _patched_members(patch, group.members)
    except _NoTargetError as exc:
        return scim_error(400, str(exc), "noTarget")
    added = set(members) - set(group.members)
    removed = set(group.members) - set(members)
    try:
        for member in added:
            kept_text("members", member)
    except ValueError as exc:
        return scim_error(400, str(exc), "invalidValue")

    # Checked before anything is written, so a refusal leaves the membership as it was.
    if added or removed:
        check_role_assignment(request, user, group.roles, scope_of(group))
        if added and not _is_connector(user):
            check_group_reach(group=group, request=request, user=user)
        refusal = org_role_refusal(group=group, members=added, request=request)
        if refusal is not None:
            return scim_error(400, refusal, "invalidValue")
        # Recovery credentials before last-admin: a drop of admin/breakglass is 403, not 409.
        store.protected.check_members_replaced(group_id, group.members, members)
        last_admin = _scim_last_admin_member_removals(request, group_name=group_id, removed=removed)
        if last_admin is not None:
            return last_admin
        # One write for the whole set. The store refuses it whole if it drops a recovery credential.
        store.update(group_id, members=members)
        _mirror_members(added=added, group_id=group_id, removed=removed, store=account_store)
        details = _audit_details(fields=["members"], added=sorted(added), removed=sorted(removed))
        audit_group_change(user.user_id, group_id, "updated", details)
    group = store.get(group_id)
    return _scim_json(
        group_to_scim_group(group, location=_location(request, "Groups", group_id)), 200, request
    )


@router.delete(
    "/Groups/{group_id}",
    dependencies=[
        Depends(require_platform_action(scopes_dict["group_delete"])),
        Depends(require_scim_group_reauth),
    ],
)
async def delete_group(group_id: str, user: CurrentUser, request: Request) -> Response:
    """Delete a group and take its name off its members' accounts."""
    store = request.app.state.group_store
    account_store = request.app.state.account_store
    group = store.get(group_id)
    if group is None:
        return scim_error(404, f"Group '{group_id}' not found")
    members = list(group.members)
    if (members) or (group.source_id):
        # Its members and every login its source ID answers lose the roles it carries.
        check_role_assignment(request, user, group.roles, scope_of(group))
    # Checked before any change, so deleting the admin group with a recovery
    # credential in it refuses whole rather than part-way through.
    store.protected.check_member_removal(group_id, members)
    last_admin = _scim_last_admin_group_change(request, group_name=group_id, after=None)
    if last_admin is not None:
        return last_admin
    try:
        delete_group_with_members(
            store,
            account_store,
            group_id,
            members,
            attributes=request.app.state.group_sensitive_attributes,
        )
    except GroupHasMembersError as exc:
        return scim_error(409, str(exc))
    await run_blocking(functools.partial(clear_deleted_group, request.app.state, group_id))
    request_ch_rbac_reconcile(request.app.state)
    details = _audit_details(
        members=members, source_id=group.source_id, source_provider=group.source_provider
    )
    audit_group_change(
        admin_id=user.user_id, change="deleted", details=details, group_name=group_id
    )
    # Last, so a key that can't be written leaves the delete audited and its access taken away.
    await run_blocking(
        functools.partial(
            drop_group_from_keys,
            actor=user.user_id,
            group=group,
            key_store=request.app.state.api_key_store,
        )
    )
    return Response(status_code=204)


def _op_kind(op) -> str:
    """The lowercase verb of a PatchOp operation (add/remove/replace)."""
    return getattr(op.op, "value", str(op.op)).lower()


class _NoTargetError(ValueError):
    """A ``replace`` whose value filter matched no current member (RFC 7644 section 3.5.2.3)."""


def _targets_members(op) -> bool:
    """Whether a group PatchOp operation acts on ``members``."""
    # op.path may be a typed ``Path`` object. Coerce to a plain string.
    path = str(op.path or "")
    if path:
        return path.lower().startswith("members")
    # A path-less add or replace names the attributes it sets in its value.
    value = op.value
    return _op_kind(op) in ("add", "replace") and isinstance(value, dict) and "members" in value


def _appended(members: list[str], usernames: list[str]) -> list[str]:
    """*members* with each of *usernames* not already in it appended, in order."""
    result = list(members)
    for username in usernames:
        if username not in result:
            result.append(username)
    return result


def _patched_members(patch, members: list[str]) -> list[str]:
    """The member list a group PatchOp leaves, worked out before anything is written.

    Per RFC 7644 section 3.5.2: ``add`` joins members, ``replace`` swaps the whole
    set (or, under a ``members[value eq "x"]`` filter, only the member it names),
    and ``remove`` drops the named members, or every member when it names none.

    Raises:
        _NoTargetError: A filtered ``replace`` names a user who is not a member.
    """
    result = list(members)
    for op in patch.operations or []:
        if not _targets_members(op):
            continue
        kind = _op_kind(op)
        path = str(op.path or "")
        match = _MEMBER_FILTER_RE.search(path)
        values = _member_values(op.value)
        if kind == "add":
            result = _appended(result, values)
        elif kind == "replace":
            if match is None:
                result = _appended([], values)
                continue
            target = match.group(1)
            if target not in result:
                raise _NoTargetError(f"'{target}' is not a member of this group")
            result = _appended([m for m in result if m != target], values)
        elif kind == "remove":
            targets = [match.group(1)] if match else values
            result = [m for m in result if m not in targets] if targets else []
    return result


def _member_values(value) -> list[str]:
    """Extract member usernames from a PatchOperation value payload."""
    if value is None:
        return []
    if isinstance(value, dict):
        # {"members": [{"value": "alice"}, ...]} or a single {"value": "alice"}
        if "value" in value:
            return [str(value["value"])]
        inner = value.get("members")
        if isinstance(inner, list):
            return [str(m["value"]) for m in inner if isinstance(m, dict) and "value" in m]
        return []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if isinstance(item, dict) and "value" in item:
                out.append(str(item["value"]))
            elif isinstance(item, str):
                out.append(item)
        return out
    if isinstance(value, str):
        return [value]
    return []


# -- Discovery (open - IdPs probe these before presenting a token) --


@router.get("/ServiceProviderConfig")
async def service_provider_config(request: Request) -> Response:
    """Static SCIM capability advertisement (RFC 7643 s5)."""
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    config = ServiceProviderConfig(  # ty: ignore[missing-argument]
        documentation_uri=None,
        patch=Patch(supported=True),
        bulk=Bulk(supported=False, max_operations=0, max_payload_size=0),
        filter=Filter(supported=True, max_results=200),
        change_password=ChangePassword(supported=False),
        sort=Sort(supported=False),
        etag=ETag(supported=False),
        authentication_schemes=[
            AuthenticationScheme(
                type="oauthbearertoken",
                name="OAuth Bearer Token",
                description="Authentication via the DFE bearer token.",
                primary=True,
            )
        ],
    )
    config.meta = None
    return JSONResponse(
        content=config.model_dump(scim_ctx=Context.RESOURCE_QUERY_RESPONSE),
        media_type=SCIM_MEDIA_TYPE,
    )


@router.get("/ResourceTypes")
async def resource_types(request: Request) -> Response:
    """Advertise the User and Group resource types."""
    types = [ResourceType.from_resource(ScimUser), ResourceType.from_resource(ScimGroup)]
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    lr = ListResponse[ResourceType](  # ty: ignore[missing-argument]
        total_results=len(types), start_index=1, items_per_page=len(types), resources=types
    )
    return JSONResponse(
        content=lr.model_dump(scim_ctx=Context.RESOURCE_QUERY_RESPONSE),
        media_type=SCIM_MEDIA_TYPE,
    )


@router.get("/Schemas")
async def schemas(request: Request) -> Response:
    """Advertise the User and Group core schemas (generated from scim2-models)."""
    defs: list[Schema] = [ScimUser.to_schema(), ScimGroup.to_schema()]
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    lr = ListResponse[Schema](  # ty: ignore[missing-argument]
        total_results=len(defs), start_index=1, items_per_page=len(defs), resources=defs
    )
    return JSONResponse(
        content=lr.model_dump(scim_ctx=Context.RESOURCE_QUERY_RESPONSE),
        media_type=SCIM_MEDIA_TYPE,
    )
