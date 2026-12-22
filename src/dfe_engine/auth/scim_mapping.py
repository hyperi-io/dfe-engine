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
    - SCIM ``User.userName`` == engine ``Account.username``
    - SCIM ``User.active``   == engine ``Account.enabled``
    - SCIM ``User.externalId`` == engine ``Account.external_id`` (IdP object id)
    - SCIM ``Group.id``          == engine ``Group.name`` (the store key)
    - SCIM ``Group.displayName`` == engine ``Group.name``
    - SCIM ``Group.externalId``  == engine ``Group.source_id`` (IdP group id)

``source_provider`` is stamped ``"scim"`` on anything provisioned through the
SCIM face so downstream tooling can tell IdP-owned records apart.
"""

import re
from datetime import datetime
from typing import TypedDict

from scim2_models import Group as ScimGroup
from scim2_models import GroupMember, GroupMembership, Meta
from scim2_models import User as ScimUser

from dfe_engine.auth.accounts import Account
from dfe_engine.auth.groups import Group
from dfe_engine.secrets import mint_value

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


def _folded_name(name: str) -> str:
    """*name* as scim2_models matches it: lower case, without the User schema's URN (RFC 7644 3.10) and then without punctuation."""
    lowered = name.strip().lower().removeprefix(f"{_USER_SCHEMA}:")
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
        user_name=account.username,
        active=account.enabled,
        external_id=account.external_id or None,
        display_name=account.username,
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
    ``username``/``password`` keys for :meth:`AccountStore.create`). SCIM
    ``groups`` is a read-only attribute on User - membership is managed via the
    Groups endpoint - so it is intentionally NOT returned here.

    Args:
        user: Inbound SCIM user (creation/replacement request).

    Returns:
        Dict with keys ``username``, ``enabled``, ``external_id``,
        ``source_provider`` and, when present on the wire, ``password``.
    """
    fields: dict[str, object] = {
        "username": user.user_name,
        # SCIM active defaults to enabled when the IdP omits it.
        "enabled": True if user.active is None else bool(user.active),
        "external_id": user.external_id or "",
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
    """
    members = [value for m in (group.members or []) if (value := m.value)]
    return {
        "name": group.display_name,
        "members": members,
        "source_id": group.external_id or "",
        "source_provider": SCIM_SOURCE_PROVIDER,
    }
