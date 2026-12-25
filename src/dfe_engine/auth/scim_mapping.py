#  Project:      dfe-engine
#  File:         auth/scim_mapping.py
#  Purpose:      Pure mappers between engine Account/Group and SCIM 2.0 wire models
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Pure mappers between the engine's local identity model and the SCIM 2.0 wire schema.

The local model is :class:`dfe_engine.auth.accounts.Account` and
:class:`dfe_engine.auth.groups.Group`, and the wire schema is the one ``scim2-models``
provides.

This layer is ADDITIVE: SCIM is a second face over the SAME gitops-backed
account/group stores. The mappers never touch a store - they translate values
only, so they can be tested in isolation.

Identity conventions:
    - SCIM ``User.id``       == engine ``Account.username`` (the store key)
    - SCIM ``User.userName`` == engine ``Account.provisioned_name``
    - SCIM ``User.emails``   == engine ``Account.email``, the primary or work one
    - SCIM ``User.active``   == engine ``Account.enabled``
    - SCIM ``User.externalId`` == engine ``Account.external_id`` (IdP object id)
    - SCIM ``Group.id``          == engine ``Group.name`` (the store key)
    - SCIM ``Group.displayName`` == engine ``Group.name``
    - SCIM ``Group.externalId``  == engine ``Group.source_id`` (IdP group id)

``source_provider`` is stamped ``"scim"`` on anything provisioned through the
SCIM face so downstream tooling can tell IdP-owned records apart.
"""

import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import TypedDict

from pydantic import validate_email
from pydantic_core import PydanticCustomError
from scim2_models import Email, GroupMember, GroupMembership, Meta
from scim2_models import Group as ScimGroup
from scim2_models import User as ScimUser

from dfe_engine.auth.accounts import Account
from dfe_engine.auth.groups import Group
from dfe_engine.secrets import mint_value
from dfe_engine.yaml_utils import check_yaml_keeps

# Marker written to ``source_provider`` for anything the SCIM face provisions.
SCIM_SOURCE_PROVIDER = "scim"


def _parse_dt(value: str) -> datetime | None:
    """Best-effort parse of an ISO 8601 timestamp. None when absent/invalid."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


_ACTIVE_WORDS = {"false": False, "true": True}

_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:user"


_EMAILS_PATH = re.compile(
    r'emails(?P<entry>\[\s*(type\s+eq\s+"(?P<type>[^"]*)"|primary\s+eq\s+"?true"?)\s*\](\.(?P<sub>\w+))?)?'
)


def _local_name(name: str) -> str:
    """*name* in lower case without the User schema's URN (RFC 7644 3.10)."""
    return name.strip().lower().removeprefix(f"{_USER_SCHEMA}:")


def _folded_name(name: str) -> str:
    """*name* as scim2_models matches it: :func:`_local_name` without punctuation."""
    lowered = _local_name(name)
    return lowered if ":" in lowered else re.sub(r"[\W_]", "", lowered)


def names_active(name: str) -> bool:
    """Whether a SCIM attribute name or path is the User ``active`` attribute."""
    return _folded_name(name) == "active"


def names_user_schema(name: str) -> bool:
    """Whether a SCIM name or path is the User schema's own, with no attribute after it."""
    return name.strip().lower().rstrip(":") == _USER_SCHEMA


def may_mean_active(name: str) -> bool:
    """Whether a name or path that is not ``active`` could be an attempt at it, which must not be ignored with a success."""
    return not names_active(name) and _folded_name(name).startswith("active")


def holds_active(value: object) -> bool:
    """Whether an object, or a list of them, has a key that is ``active`` or could be an attempt at it."""
    items = value if isinstance(value, list) else [value]
    keys = [key for item in items if isinstance(item, dict) for key in item]
    return any(names_active(key) or may_mean_active(key) for key in keys)


def active_flag(value: object) -> bool:
    """The state a SCIM ``active`` value asks for: a boolean, or ``"True"``/``"False"`` in any case, as Entra sends.

    Raises:
        ValueError: *value* is anything else. Guessing would leave a person who was meant to be disabled signed in.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in _ACTIVE_WORDS:
        return _ACTIVE_WORDS[value.lower()]
    raise ValueError("active must be true or false")


def _states(values: Iterable[object]) -> set[bool]:
    """The states *values* read as, leaving out each that :func:`active_flag` refuses."""
    found = set()
    for value in values:
        try:
            found.add(active_flag(value))
        except ValueError:
            continue
    return found


def _sent_values(body: dict) -> Iterator[tuple[str, object]]:
    """Each attribute name or path a User or PatchOp *body* sets, with its value as sent."""
    operations = next((v for k, v in body.items() if k.lower() == "operations"), None)
    if operations is None:
        yield from body.items()
    for operation in operations if isinstance(operations, list) else []:
        fields = {k.lower(): v for k, v in operation.items()} if isinstance(operation, dict) else {}
        if str(fields.get("op")).lower() not in ("add", "replace"):
            continue
        path, value = str(fields.get("path") or ""), fields.get("value")
        if isinstance(value, dict) and (not path.strip() or names_user_schema(path)):
            yield from value.items()
        else:
            yield path, value


def asks_only_to_disable(body: object) -> bool:
    """Whether a User or PatchOp *body*, read as sent, gives ``active`` as false and nowhere as true.

    It reads a body the parser refuses, so a person can be disabled by one.
    """
    clear: set[bool] = set()
    unclear: set[bool] = set()
    for name, value in _sent_values(body) if isinstance(body, dict) else ():
        values = value if isinstance(value, list) else [value]
        if names_active(name):
            clear |= _states(values)
        elif may_mean_active(name) or not name.strip() or names_user_schema(name):
            nested = [
                v for i in values if isinstance(i, dict) for k, v in i.items() if names_active(k)
            ]
            unclear |= _states([*values, *nested])
    return clear == {False} and True not in unclear


def take_emails(body: object) -> object:
    """Remove ``emails`` from a SCIM User *body* and return its value, None when absent.

    scim2_models refuses the whole user over one address it finds unusable.
    """
    emails = None
    if not isinstance(body, dict):
        return emails
    for name in [name for name in body if _folded_name(name) == "emails"]:
        emails = body.pop(name)
    return emails


def usable_email(address: str) -> str:
    """*address* when a SCIM email can hold it, else empty, as for a special-use domain such as ``.local``."""
    try:
        return validate_email(address)[1]
    except PydanticCustomError:
        return ""


def _text(name: str, value: object) -> str:
    """*value* as the text of the attribute *name*, empty for null."""
    if value is None:
        return ""
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError(f"{name} must be text")
    return value


def kept_text(name: str, value: str) -> str:
    """The *value* of the attribute *name*.

    Raises:
        ValueError: The store can't keep it.
    """
    try:
        return check_yaml_keeps(value)
    except ValueError as exc:
        raise ValueError(f"{name} {exc}") from exc


def provisioned_email(emails: object, *, any_entry: bool = False) -> str | None:
    """The address an account keeps of SCIM ``emails``: the primary, else the ``work`` one, else None. *any_entry* takes the first whatever its type.

    Raises:
        ValueError: *emails* is not a list of objects with text values.
    """
    entries = [] if emails is None else emails if isinstance(emails, list) else [emails]
    kept: dict[bool, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("emails must be a list of objects")
        fields = {_folded_name(str(name)): value for name, value in entry.items()}
        address = _text("emails", fields.get("value")).strip()
        primary = str(fields.get("primary")).lower() == "true"
        if address and (primary or any_entry or str(fields.get("type")).lower() == "work"):
            kept.setdefault(primary, address)
    return kept.get(True, kept.get(False))


def patched_identity(path: str, value: object, *, op: str) -> dict[str, str]:
    """The ``scim_user_name``, ``external_id`` and ``email`` one PATCH operation gives an account.

    Raises:
        ValueError: The operation names one of them in a form that can't be applied.
    """
    if not path.strip() or names_user_schema(path):
        updates: dict[str, str] = {}
        for name, item in value.items() if isinstance(value, dict) else ():
            updates |= patched_identity(str(name), item, op=op)
        return updates
    folded = _folded_name(path)
    value = None if op == "remove" else value
    if folded == "username":
        if not (user_name := _text("userName", value)).strip():
            raise ValueError("userName can't be empty")
        return {"scim_user_name": user_name}
    if folded == "externalid":
        return {"external_id": _text("externalId", value)}
    if not folded.startswith("emails"):
        return {}
    named = _EMAILS_PATH.fullmatch(_local_name(path))
    if named is None:
        raise ValueError(f"The path {path!r} is not supported")
    if named["type"] not in (None, "work") or named["sub"] not in (None, "value"):
        return {}
    one_entry = bool(named["entry"])
    if one_entry and (value is None or isinstance(value, str)):
        return {"email": _text("emails", value).strip()}
    email = provisioned_email(value, any_entry=one_entry)
    # An add of other addresses leaves the one the account keeps.
    return {} if email is None and op == "add" else {"email": email or ""}


# -- Account <-> SCIM User ------------------------------------


def account_to_scim_user(
    account: Account,
    *,
    groups: list[str] | None = None,
    location: str | None = None,
) -> ScimUser:
    """Map an engine :class:`Account` to a SCIM :class:`User`.

    Args:
        account: The engine account to represent.
        groups: Group names the account belongs to (read-only membership view).
            Falls back to ``account.groups`` when not supplied.
        location: Absolute URL of this resource, for ``meta.location``.

    Returns:
        A populated SCIM ``User`` (password never emitted).
    """
    member_of = account.groups if groups is None else groups
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    user = ScimUser(  # ty: ignore[missing-argument]
        id=account.username,
        user_name=account.provisioned_name,
        active=account.enabled,
        external_id=account.external_id or None,
        display_name=account.provisioned_name,
        emails=[Email(value=account.email, type=Email.Type.work, primary=True)]
        if usable_email(account.email)
        else None,
        groups=[GroupMembership(value=g, display=g) for g in member_of] or None,
    )
    user.meta = Meta(
        resource_type="User",
        created=_parse_dt(account.created_at),
        last_modified=_parse_dt(account.updated_at),
        location=location,
    )
    return user


def scim_user_to_account_fields(user: ScimUser) -> dict[str, object]:
    """Extract the writable engine-account fields from a SCIM :class:`User`.

    The returned dict is shaped for :meth:`AccountStore.update` (and the
    ``scim_user_name``/``password`` keys for :meth:`AccountStore.create`). SCIM
    ``groups`` is a read-only attribute on User - membership is managed via the
    Groups endpoint - so it is intentionally NOT returned here.

    Args:
        user: Inbound SCIM user (creation/replacement request).

    Returns:
        Dict with keys ``scim_user_name``, ``enabled``, ``external_id``,
        ``source_provider`` and, when present on the wire, ``password``.

    Raises:
        ValueError: The store can't keep the ``userName`` or ``externalId``.
    """
    fields: dict[str, object] = {
        "scim_user_name": kept_text("userName", user.user_name or ""),
        # SCIM active defaults to enabled when the IdP omits it.
        "enabled": True if user.active is None else bool(user.active),
        "external_id": kept_text("externalId", user.external_id or ""),
        "source_provider": SCIM_SOURCE_PROVIDER,
    }
    if user.password:
        fields["password"] = user.password
    return fields


def generate_provisioning_password() -> str:
    """Return a strong random password for an SSO-provisioned account.

    IdP-provisioned users authenticate via the IdP, not a local password, but
    the store requires a bcrypt-hashable secret. This mints one they never use.
    """
    return mint_value()


# -- Group <-> SCIM Group -------------------------------------


def group_to_scim_group(group: Group, *, location: str | None = None) -> ScimGroup:
    """Map an engine :class:`Group` to a SCIM :class:`Group`.

    Args:
        group: The engine group to represent.
        location: Absolute URL of this resource, for ``meta.location``.

    Returns:
        A populated SCIM ``Group`` with member references.
    """
    # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
    scim_group = ScimGroup(  # ty: ignore[missing-argument]
        id=group.name,
        display_name=group.name,
        external_id=group.source_id or None,
        members=[GroupMember(value=m, display=m) for m in group.members] or None,
    )
    scim_group.meta = Meta(resource_type="Group", location=location)
    return scim_group


class ScimGroupFields(TypedDict):
    """The writable engine-group fields a SCIM group carries."""

    name: str | None
    members: list[str]
    source_id: str
    source_provider: str


def scim_group_to_group_fields(group: ScimGroup) -> ScimGroupFields:
    """Extract the writable engine-group fields from a SCIM :class:`Group`.

    Args:
        group: Inbound SCIM group (creation/replacement request).

    Returns:
        Dict with keys ``name``, ``members``, ``source_id`` and
        ``source_provider``. ``roles`` is not set by SCIM (IdPs do not manage
        DFE role bindings) - the caller supplies an empty default.

    Raises:
        ValueError: The store can't keep the ``externalId`` or a member.
    """
    members = [kept_text("members", m.value) for m in (group.members or []) if m.value]
    return {
        "name": group.display_name,
        "members": members,
        "source_id": kept_text("externalId", group.external_id or ""),
        "source_provider": SCIM_SOURCE_PROVIDER,
    }
