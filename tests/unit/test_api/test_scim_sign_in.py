#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_scim_sign_in.py
#  Purpose:      A person an IdP provisions over SCIM signs in to that account, and nobody else does
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The connector's own requests and the sign-in callback, end to end."""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS
from dfe_engine.auth.jit import JitProvisioner
from dfe_engine.auth.oidc.rp import NormalizedIdentity
from tests.support.oidc import ManyOidcRp, serve_provider
from tests.unit.test_api.scim_payloads import (
    CONNECTORS,
    NEW,
    OLD,
    entra_group,
    entra_user,
    okta_user,
    patch,
)

BASE = "/api/v1/scim/v2"
JANE = "jane@example.com"


class Idp:
    """One identity provider, ``idp``: its SCIM connector and its sign-ins."""

    def __init__(self, app: FastAPI, client: TestClient) -> None:
        """Serve ``idp`` and ``other``, bind ``scim`` to ``idp`` and mint the connector's key."""
        for name in ("idp", "other"):
            serve_provider(app, name)
        self.store = app.state.account_store
        self.groups = app.state.group_store
        bindings = {"scim": "idp"}
        app.state.settings.auth.source_provider_bindings = bindings
        app.state.jit_provisioner = JitProvisioner(
            self.store, self.groups, source_provider_bindings=bindings
        )
        app.state.oidc_rp = self._rp = ManyOidcRp()
        self.key = app.state.api_key_store.create("connector", groups=["dfe-admins"])[1]
        self.authorization = "Bearer {key}"
        self._client = client

    def scim(self, method: str, path: str, body: dict[str, Any] | None = None):
        """Send one connector request."""
        headers = {"Authorization": self.authorization.format(key=self.key)}
        return self._client.request(method, f"{BASE}/{path}", json=body, headers=headers)

    def provision(self, body: dict[str, Any], *, group: str = "analysts") -> str:
        """Create a user and push it into *group*, which an admin has given a role. Returns the id."""
        created = self.scim("POST", "Users", body)
        assert created.status_code == 201, created.text
        user_id = created.json()["id"]
        if self.groups.get(group) is None:
            pushed = self.scim("POST", "Groups", entra_group(group))
            assert pushed.status_code == 201, pushed.text
            self.groups.update(group, roles=["data_viewer"])
        member = {"op": "Add", "path": "members", "value": [{"$ref": None, "value": user_id}]}
        assert self.scim("PATCH", f"Groups/{group}", patch(member)).status_code == 200
        return user_id

    def sign_in(self, subject: str, email: str, *, via: str = "idp", verified: bool = True):
        """Run *via*'s callback as *subject*, whose token holds no groups."""
        self._rp.identities[via] = NormalizedIdentity(
            email=email, email_verified=verified, groups=[], subject=subject
        )
        self._client.cookies.clear()
        return self._client.get(
            f"https://testserver/api/v1/auth/oidc/{via}/callback", follow_redirects=False
        )

    def landed(self, subject: str, email: str, **kwargs: Any) -> dict[str, Any]:
        """The account a successful sign-in is a session of."""
        answer = self.sign_in(subject, email, **kwargs)
        assert answer.status_code == 200, answer.text
        bearer = {"Authorization": f"Bearer {answer.json()['access_token']}"}
        self._client.cookies.clear()
        return self._client.get("/api/v1/auth/accounts/me", headers=bearer).json()


@pytest.fixture
def idp(app: FastAPI, client: TestClient) -> Idp:
    """An IdP whose connector and sign-ins reach the app."""
    return Idp(app, client)


def _reasons(events: list[dict]) -> list[str]:
    return [event["reason"] for event in events if event["event"] == "auth.jit.login_refused"]


@pytest.mark.parametrize("name", CONNECTORS)
def test_a_person_a_default_connector_provisions_signs_in_to_that_account(idp: Idp, name: str):
    connector = CONNECTORS[name]
    idp.authorization = connector.authorization
    found = idp.scim("GET", f'Users?filter=userName eq "{OLD}"').json()
    assert found["totalResults"] == 0

    user_id = idp.provision(connector.create)

    me = idp.landed(connector.subject, OLD)
    assert (me["username"], me["groups"]) == (user_id, ["analysts"])

    method, body = connector.move
    moved = idp.scim(method, f"Users/{user_id}", body)
    assert moved.status_code == 200, moved.text
    found = idp.scim("GET", f'Users?filter=userName eq "{NEW}"').json()["Resources"]
    assert [(user["id"], user["emails"][0]["value"]) for user in found] == [(user_id, NEW)]
    assert idp.landed(connector.subject, NEW)["username"] == user_id

    method, body = connector.disable
    assert idp.scim(method, f"Users/{user_id}", body).json()["active"] is False
    assert idp.sign_in(connector.subject, NEW).status_code == 401
    assert idp.scim("DELETE", f"Users/{user_id}").status_code == 204


# id -> (whether jane has signed in, whether SCIM then disables her, the sign-in, the audited reason)
_ELSE = "eve@example.com"
_REFUSED: dict[str, tuple[bool, bool, dict[str, Any], str]] = {
    "a_second_subject": (True, False, {"subject": "s-2"}, "second_subject"),
    "a_second_subject_once_disabled": (True, True, {"subject": "s-2"}, "second_subject"),
    "a_new_subject_on_a_disabled_account": (
        False,
        True,
        {"subject": "s-2"},
        "account_disabled",
    ),
    "the_account_name": (
        False,
        False,
        {"subject": "jane-example-com", "email": _ELSE},
        "subject_unconfirmed",
    ),
    "the_account_name_once_joined": (
        True,
        False,
        {"subject": "jane-example-com", "email": _ELSE},
        "subject_unconfirmed",
    ),
    "a_subject_that_folds_to_the_name": (
        False,
        False,
        {"subject": "jane.example.com", "email": _ELSE},
        "subject_unconfirmed",
    ),
    "the_mail_nickname": (False, False, {"subject": "jane", "email": _ELSE}, "no_role_granted"),
    "an_unverified_email": (
        False,
        False,
        {"subject": "s-2", "verified": False},
        "email_untrusted",
    ),
    "an_untrusted_domain": (
        False,
        False,
        {"subject": "s-2", "email": "jane@example.org"},
        "email_untrusted",
    ),
    "a_provider_scim_is_not_bound_to": (
        False,
        False,
        {"subject": "s-2", "via": "other"},
        "email_held",
    ),
}


@pytest.mark.parametrize("case", _REFUSED)
def test_nobody_else_signs_in_to_it(idp: Idp, audit_events: list[dict], case: str):
    joined, disabled, attempt, reason = _REFUSED[case]
    user_id = idp.provision(entra_user(JANE))
    if joined:
        assert idp.landed("s-1", JANE)["username"] == user_id
    if disabled:
        off = patch({"op": "Replace", "path": "active", "value": "False"})
        assert idp.scim("PATCH", f"Users/{user_id}", off).status_code == 200
    before = idp.store.list()

    sign_in: dict[str, Any] = {"email": JANE, **attempt}
    refused = idp.sign_in(**sign_in)

    assert refused.status_code == 401, refused.text
    assert _reasons(audit_events) == [reason]
    assert idp.store.list() == before


def test_the_first_subject_joins_and_every_later_one_is_refused(idp: Idp, audit_events: list[dict]):
    user_id = idp.provision(entra_user(JANE))

    assert idp.landed("s-1", JANE)["username"] == user_id
    later = [idp.sign_in(subject, JANE).status_code for subject in ("s-2", "s-3")]

    assert later == [401, 401]
    assert _reasons(audit_events) == ["second_subject", "second_subject"]
    assert idp.landed("s-1", JANE)["username"] == user_id


def test_two_user_names_that_fold_together_stay_two_people(idp: Idp, audit_events: list[dict]):
    first = idp.provision(okta_user(JANE))
    second = idp.provision({**okta_user("jane.example.com"), "emails": okta_user(NEW)["emails"]})

    assert (first, second[:17]) == ("jane-example-com", "jane-example-com-")
    assert idp.landed("s-1", JANE)["username"] == first
    assert idp.landed("s-2", NEW)["username"] == second
    # Its own userName as the subject looks up the first account, which isn't its.
    assert idp.sign_in("jane.example.com", _ELSE).status_code == 401
    assert _reasons(audit_events) == ["subject_unconfirmed"]


def test_an_address_the_sign_in_account_holds_stays_with_it(idp: Idp, audit_events: list[dict]):
    idp.groups.create("local-role", ["data_viewer"], members=["s-1"])
    assert idp.landed("s-1", JANE)["username"] == "s-1"

    twin = idp.provision(entra_user(JANE))

    assert idp.store.get(twin).email_verified is False
    (logged,) = [event for event in audit_events if "held_by" in event]
    assert (logged["account"], logged["held_by"]) == (twin, ["s-1"])
    assert idp.landed("s-1", JANE)["username"] == "s-1"
    off = patch({"op": "Replace", "path": "active", "value": "False"})
    assert idp.scim("PATCH", f"Users/{twin}", off).json()["active"] is False

    # Sent again once nobody else holds it, the address is the provisioned account's.
    idp.store.update("s-1", email="", email_verified=None)
    again = patch({"op": "Replace", "path": 'emails[type eq "work"].value', "value": JANE})
    assert idp.scim("PATCH", f"Users/{twin}", again).status_code == 200
    assert idp.store.get(twin).email_verified is True


@pytest.mark.parametrize("user_name", ["admin", "ADMIN", BREAKGLASS])
def test_a_recovery_user_name_is_taken_whether_or_not_it_is_stored(idp: Idp, user_name: str):
    before = idp.store.list()

    refused = idp.scim("POST", "Users", okta_user(JANE, userName=user_name))

    assert (refused.status_code, refused.json()["scimType"]) == (409, "uniqueness")
    assert idp.store.list() == before


@pytest.mark.parametrize("user_name", ["admin!", "@breakglass"])
def test_a_user_name_that_folds_to_a_recovery_name_gets_another(idp: Idp, user_name: str):
    created = idp.scim("POST", "Users", okta_user(JANE, userName=user_name))

    assert created.status_code == 201, created.text
    assert created.json()["id"].rpartition("-")[0] == user_name.strip("@!")


@pytest.mark.parametrize(
    ("method", "body"),
    [
        pytest.param("PUT", okta_user(JANE, userName="admin"), id="put-email"),
        pytest.param("PUT", okta_user("root@example.com", userName="jane"), id="put-name"),
        pytest.param("PATCH", patch({"op": "add", "value": {"userName": "jane"}}), id="name"),
        pytest.param(
            "PATCH",
            patch({"op": "add", "path": "emails", "value": okta_user(JANE)["emails"]}),
            id="email",
        ),
        pytest.param("PATCH", patch({"op": "remove", "path": "emails"}), id="remove-email"),
    ],
)
def test_scim_leaves_a_recovery_accounts_name_and_address(
    idp: Idp, method: str, body: dict[str, Any]
):
    idp.store.update("admin", email="root@example.com", email_verified=True)
    before = idp.store.get("admin")

    refused = idp.scim(method, "Users/admin", body)

    assert (refused.status_code, refused.json()["scimType"]) == (403, "mutability")
    assert idp.store.get("admin") == before


def test_a_recovery_accounts_address_never_reaches_it(idp: Idp):
    idp.store.update("admin", email=JANE, email_verified=True)

    user_id = idp.provision(entra_user(JANE))

    assert idp.landed("s-1", JANE)["username"] == user_id != "admin"


class TestConnectorKey:
    """An API key in ``Authorization``, where every IdP connector puts it."""

    FORMS = ("Bearer {key}", "bearer {key}", "{key}")

    @pytest.mark.parametrize("form", FORMS)
    def test_the_scim_routes_take_it(self, idp: Idp, form: str):
        idp.authorization = form

        assert idp.scim("GET", "Users").status_code == 200

    @pytest.mark.parametrize("form", FORMS)
    @pytest.mark.parametrize("path", ["auth/accounts", "auth/me", "auth/groups", "orgs"])
    def test_no_other_route_does(self, idp: Idp, client: TestClient, form: str, path: str):
        headers = {"Authorization": form.format(key=idp.key)}

        assert client.get(f"/api/v1/{path}", headers=headers).status_code == 401

    def test_a_key_that_is_wrong_or_revoked_is_refused(self, idp: Idp, app: FastAPI):
        idp.authorization = "Bearer {key}x"
        assert idp.scim("GET", "Users").status_code == 401

        idp.authorization = "Bearer {key}"
        app.state.api_key_store.revoke(idp.key.split("_")[2])
        assert idp.scim("GET", "Users").status_code == 401
