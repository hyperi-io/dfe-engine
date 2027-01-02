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
from tests.support.throttle_clock import freeze_throttle_clock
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
OFF = {"op": "Replace", "path": "active", "value": "False"}


class Idp:
    """One identity provider, ``idp``: its SCIM connector and its sign-ins."""

    def __init__(self, app: FastAPI, client: TestClient) -> None:
        """Serve ``idp`` and ``other``, bind ``scim`` to ``idp`` and mint the connector's key."""
        for name in ("idp", "other"):
            serve_provider(app, name)
        self.store = app.state.account_store
        self.groups = app.state.group_store
        self._app = app
        self.bind({"scim": "idp"})
        app.state.oidc_rp = self._rp = ManyOidcRp()
        self.key = app.state.api_key_store.create("connector", groups=["dfe-admins"])[1]
        self.authorization = "Bearer {key}"
        self._client = client

    def bind(self, bindings: dict[str, str]) -> None:
        """Set ``auth.source_provider_bindings``, as an engine restarted on them has it."""
        self._app.state.settings.auth.source_provider_bindings = bindings
        self._app.state.jit_provisioner = JitProvisioner(
            self.store, self.groups, source_provider_bindings=bindings
        )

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


@pytest.fixture(autouse=True)
def _frozen_throttle_clock(monkeypatch):
    """Stop the throttle's clock, so a 2 s wait can't run out partway through a test."""
    freeze_throttle_clock(monkeypatch)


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
        assert idp.scim("PATCH", f"Users/{user_id}", patch(OFF)).status_code == 200
    before = idp.store.list()

    sign_in: dict[str, Any] = {"email": JANE, **attempt}
    refused = idp.sign_in(**sign_in)

    assert refused.status_code == 401, refused.text
    assert _reasons(audit_events) == [reason]
    assert idp.store.list() == before


@pytest.mark.parametrize("content", ["", "# bob\n"])
@pytest.mark.parametrize("subject", ["bob", "BOB", "s-1"])
@pytest.mark.parametrize("enabled", [True, False])
def test_an_emptied_account_is_restored_before_its_owner_signs_in(
    idp: Idp, audit_events: list[dict], content: str, subject: str, enabled: bool
):
    """``s-1`` is linked to bob by email. The others carry his name."""
    idp.groups.create("staff", ["data_viewer"], members=["bob", "s-1"])
    idp.store.create("bob", "", email=JANE, email_verified=True, source_provider="scim")
    assert idp.landed("s-1", JANE)["username"] == "bob"
    path = idp.store._dir / "bob.yaml"
    idp.store.update("bob", enabled=enabled)
    before = path.read_text()
    path.write_text(content)

    refused = idp.sign_in(subject, JANE if subject == "s-1" else _ELSE)

    assert (refused.status_code, refused.json()["code"]) == (401, "account_emptied")
    assert "administrator to restore it" in refused.json()["detail"]
    assert _reasons(audit_events) == ["account_emptied"]
    assert path.read_text() == content
    path.write_text(before)
    assert idp.sign_in("s-1", JANE).status_code == (200 if enabled else 401)


# The damaged file, whose it is, what it holds and the answer to a first sign-in as Jane.
_DAMAGED = {
    "her_own_emptied": ("jane-example-com", "", (401, "account_emptied")),
    "her_own_not_yaml": ("jane-example-com", "{not: [yaml", (401, "account_emptied")),
    "her_email_under_another_name": (
        "u-7",
        "email: JANE@example.com\nenabled: [no]\n",
        (401, "account_emptied"),
    ),
    "someone_elses_emptied": ("u-7", "", (503, "service_unavailable")),
    "someone_elses_not_yaml": ("u-7", "{not: [yaml", (503, "service_unavailable")),
    "an_empty_email": ("u-7", "email: ''\nenabled: [no]\n", (503, "service_unavailable")),
}


@pytest.mark.parametrize("case", _DAMAGED)
def test_a_first_sign_in_waits_while_a_damaged_account_may_be_theirs(
    idp: Idp, audit_events: list[dict], case: str
):
    name, content, answer = _DAMAGED[case]
    idp.groups.create("staff", ["data_viewer"], members=["s-1"])
    for username, email in ((name, JANE), ("ann", "ann@example.com")):
        idp.store.create(username, "", email=email, email_verified=True, source_provider="scim")
    idp.groups.add_member("staff", "ann")
    assert idp.landed("s-2", "ann@example.com")["username"] == "ann"
    idp.store.update(name, enabled=False)
    path = idp.store._dir / f"{name}.yaml"
    before = path.read_text()
    path.write_text(content)

    refused = idp.sign_in("s-1", JANE)

    assert (refused.status_code, refused.json()["code"]) == answer
    assert _reasons(audit_events) == (["account_emptied"] if answer[0] == 401 else [])
    assert idp.store.get("s-1") is None
    assert idp.landed("s-2", "ann@example.com")["username"] == "ann"
    path.write_text(before)
    assert idp.sign_in("s-1", JANE).json()["code"] == "account_disabled"


@pytest.mark.parametrize(
    ("file", "content"),
    [
        ("u-7.yaml", f"email: {_ELSE}\nenabled: [no]\n"),
        ("links/u-7.yaml", "{not: [yaml"),
        ("breakglass.yaml", "{not: [yaml"),
    ],
)
@pytest.mark.parametrize("email", [JANE, "new@example.com"])
def test_a_first_sign_in_goes_past_a_damaged_file_that_is_not_theirs(
    idp: Idp, file: str, content: str, email: str
):
    idp.groups.create("staff", ["data_viewer"], members=["s-1"])
    user_id = idp.provision(entra_user(JANE))
    path = idp.store._dir / file
    path.parent.mkdir(exist_ok=True)
    path.write_text(content)

    assert idp.landed("s-1", email)["username"] == (user_id if email == JANE else "s-1")


def test_the_first_subject_joins_and_every_later_one_is_refused(idp: Idp, audit_events: list[dict]):
    user_id = idp.provision(entra_user(JANE))

    assert idp.landed("s-1", JANE)["username"] == user_id
    later = [idp.sign_in(subject, JANE).status_code for subject in ("s-2", "s-3")]

    assert later == [401, 401]
    assert _reasons(audit_events) == ["second_subject", "second_subject"]
    assert idp.landed("s-1", JANE)["username"] == user_id


@pytest.mark.parametrize("bindings", [{}, {"scim": "gone"}, {"other": "idp"}])
@pytest.mark.parametrize("via", ["idp", "other"])
def test_nobody_joins_until_scim_is_bound_to_their_provider(
    idp: Idp, audit_events: list[dict], bindings: dict[str, str], via: str
):
    user_id = idp.provision(entra_user(JANE))
    idp.bind(bindings)

    refused = idp.sign_in("s-1", JANE, via=via)

    assert (refused.status_code, refused.json()["code"]) == (401, "email_held")
    assert _reasons(audit_events) == ["email_held"]
    assert idp.store.get(user_id).identities == []


@pytest.mark.parametrize(
    ("stored", "claimed"),
    [
        ("sam@example.com", "\u017fam@example.com"),
        ("kim@example.com", "\u212aim@example.com"),
        ("strasse@example.com", "stra\u00dfe@example.com"),
        ("fiona@example.com", "\ufb01ona@example.com"),
    ],
)
def test_addresses_compare_with_ascii_case_folding(idp: Idp, stored: str, claimed: str):
    user_id = idp.provision(entra_user(stored))

    assert idp.sign_in("s-2", claimed).status_code == 401
    assert idp.store.get(user_id).identities == []
    assert idp.landed("s-1", stored.upper())["username"] == user_id


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
def test_scim_leaves_the_email_of_an_account_another_provider_owns(idp: Idp, method: str):
    idp.groups.create("other-role", ["data_viewer"], members=["boss"])
    assert idp.landed("boss", "boss@example.com", via="other")["username"] == "boss"
    body = okta_user(_ELSE, userName="boss")
    if method == "PATCH":
        body = patch({"op": "replace", "path": "emails", "value": body["emails"]})

    answer = idp.scim(method, "Users/boss", body)

    assert answer.status_code == 200, answer.text
    boss = idp.store.get("boss")
    assert (boss.email, boss.email_verified) == ("boss@example.com", True)
    assert idp.sign_in("eve-sub", _ELSE).status_code == 401
    assert idp.landed("boss", "boss@example.com", via="other")["username"] == "boss"
    # Turning the person off still works, whoever owns the account.
    assert idp.scim("PATCH", "Users/boss", patch(OFF)).json()["active"] is False


def test_a_name_a_group_lists_needs_the_rights_to_grant_its_roles(idp: Idp, app: FastAPI):
    roles = app.state.role_config.roles
    permissions = [f"{noun}:{verb}" for noun in ("account", "group") for verb in ("read", "write")]
    roles["provisioner"] = roles["infra_admin"].model_copy(update={"permissions": permissions})
    idp.groups.create("provisioners", ["provisioner"])
    idp.groups.add_member("dfe-admins", "jane-example-com")
    # Its account name is taken already, so a clash with it gets the next name and no roles.
    idp.groups.add_member("dfe-admins", "operator")
    admin_key = idp.key
    idp.key = app.state.api_key_store.create("limited", groups=["provisioners"])[1]

    refused = idp.scim("POST", "Users", okta_user(_ELSE, userName="jane_example.com"))
    beside = idp.scim("POST", "Users", okta_user(NEW, userName="operator!"))
    plain = idp.scim("POST", "Users", okta_user(OLD))

    assert refused.status_code == 403, refused.text
    assert refused.headers["content-type"].startswith("application/scim+json")
    assert idp.store.get("jane-example-com") is None
    assert (beside.status_code, plain.status_code) == (201, 201)
    assert beside.json()["id"].startswith("operator-")
    idp.key = admin_key
    assert idp.scim("POST", "Users", okta_user(JANE)).json()["id"] == "jane-example-com"


def test_a_provisioned_password_signs_in_with_the_user_name(idp: Idp, client: TestClient):
    password = "p" * 14
    body = okta_user(JANE, userName="jane.doe", password=password)
    assert idp.scim("POST", "Users", body).json()["id"] == "jane-doe"

    def login(username: str, sent: str = password) -> tuple[int, str]:
        client.cookies.clear()
        form = {"username": username, "password": sent}
        answer = client.post("/api/v1/auth/login", json=form)
        if answer.status_code != 200:
            return answer.status_code, answer.json()["detail"]
        bearer = {"Authorization": f"Bearer {answer.json()['access_token']}"}
        me = client.get("/api/v1/auth/accounts/me", headers=bearer).json()
        return answer.status_code, me["username"]

    unknown = login("nobody")
    assert [login("jane.doe"), login("JANE.DOE"), login("jane-doe")] == [(200, "jane-doe")] * 3
    assert [login("jane_doe"), login("admin")] == [unknown] * 2

    # A stored name always comes first.
    idp.store.create("jane.doe", "n" * 14)
    assert login("jane.doe", "n" * 14) == (200, "jane.doe")
    assert login("jane.doe") == unknown
    idp.store.delete("jane.doe")

    assert idp.scim("PATCH", "Users/jane-doe", patch(OFF)).status_code == 200
    assert login("jane.doe") == (401, "Account disabled")
    idp.store.update("jane-doe", enabled=True)
    guesses = [login("jane.doe", "wrong-password-1")[0] for _ in range(12)]
    assert guesses[-1] == 429
    assert login("jane-doe")[0] == 429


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
    assert idp.scim("PATCH", f"Users/{twin}", patch(OFF)).json()["active"] is False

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
