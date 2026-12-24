#  Project:      dfe-engine
#  File:         tests/unit/test_api/scim_payloads.py
#  Purpose:      The SCIM requests Okta and Entra send by default, for one person
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The samples each IdP publishes, with only the person and the domain changed.

- Okta: https://developer.okta.com/docs/api/openapi/okta-scim/guides/scim-20/
- Entra: https://learn.microsoft.com/en-us/entra/identity/app-provisioning/use-scim-to-provision-users-and-groups
- Entra's text ``active``: https://learn.microsoft.com/en-us/entra/identity/app-provisioning/application-provisioning-config-problem-scim-compatibility
"""

from dataclasses import dataclass
from typing import Any

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def patch(*operations: dict[str, Any]) -> dict[str, Any]:
    """A PatchOp body of *operations*."""
    return {"schemas": [PATCH_SCHEMA], "Operations": list(operations)}


def okta_user(address: str, **changes: Any) -> dict[str, Any]:
    """The body Okta creates and replaces a user with, whose Okta username is *address*."""
    return {
        "schemas": [USER_SCHEMA],
        "userName": address,
        "name": {"givenName": "Test", "familyName": "User"},
        "emails": [{"primary": True, "value": address, "type": "work"}],
        "displayName": "Test User",
        "locale": "en-US",
        "externalId": "00ujl29u0le5T6Aj10h7",
        "groups": [],
        "active": True,
        **changes,
    }


def entra_user(address: str) -> dict[str, Any]:
    """The body Entra creates a user with, whose UPN and mail are *address*."""
    return {
        "schemas": [
            USER_SCHEMA,
            "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User",
        ],
        "externalId": address.partition("@")[0],
        "userName": address,
        "active": True,
        "emails": [{"primary": True, "type": "work", "value": address}],
        "meta": {"resourceType": "User"},
        "name": {
            "formatted": "givenName familyName",
            "familyName": "familyName",
            "givenName": "givenName",
        },
        "roles": [],
    }


def entra_group(name: str) -> dict[str, Any]:
    """The body Entra creates a group with."""
    return {
        "schemas": [
            "urn:ietf:params:scim:schemas:core:2.0:Group",
            "http://schemas.microsoft.com/2006/11/ResourceManagement/ADSCIM/2.0/Group",
        ],
        "externalId": "8aa1a0c0-c4c3-4bc0-b4a5-2ef676900159",
        "displayName": name,
        "meta": {"resourceType": "Group"},
    }


@dataclass(frozen=True, slots=True)
class Connector:
    """What one IdP sends over a person's life, each update as its method and body."""

    authorization: str
    create: dict[str, Any]
    disable: tuple[str, dict[str, Any]]
    move: tuple[str, dict[str, Any]]
    subject: str


OLD = "jane.doe@example.com"
NEW = "jane.roe@example.com"

CONNECTORS = {
    "okta": Connector(
        authorization="{key}",
        # Okta sends a placeholder password with password sync off.
        create=okta_user(OLD, password="1mz050nq"),
        disable=("PUT", okta_user(NEW, active=False)),
        move=("PUT", okta_user(NEW)),
        subject="00uid4BxXw6I6TV4m0g3",
    ),
    "entra": Connector(
        authorization="Bearer {key}",
        create=entra_user(OLD),
        disable=("PATCH", patch({"op": "Replace", "path": "active", "value": "False"})),
        move=(
            "PATCH",
            patch(
                {"op": "Replace", "path": 'emails[type eq "work"].value', "value": NEW},
                {"op": "Replace", "path": "name.familyName", "value": "Roe"},
                {"op": "Replace", "path": "userName", "value": NEW},
            ),
        ),
        subject="AAAAAAAAAAAAAAAAAAAAAIkzqFVrSaSaFHy782bbtaQ",
    ),
}
