#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_oidc_link.py
#  Purpose:      API tests for linking an IdP sign-in to a local account by its password
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.auth.identity_links import LINK_TICKET_AUDIENCE
from dfe_engine.auth.jit import JitProvisioner
from dfe_engine.auth.oidc.rp import NormalizedIdentity
from dfe_engine.auth.scim_mapping import SCIM_SOURCE_PROVIDER
from tests.support.oidc import serve_provider

_EMAIL = "kaz@example.test"
_PASSWORD = "kaz-local-password-1"
_SUBJECT = "stub-kaz"


class _VerifiedOidcRp:
    """An RP stub whose stub provider vouches for kaz's email."""

    def has_provider(self, name: str) -> bool:
        """Serve the stub provider only."""
        return name == "stub"

    async def handle_callback(self, provider: str, request: object) -> NormalizedIdentity:
        """Answer every callback with kaz's verified identity."""
        return NormalizedIdentity(
            email=_EMAIL, email_verified=True, groups=["g1"], name="Kaz", subject=_SUBJECT
        )

    async def login_authorization_url(
        self, provider: str, request: object, redirect_uri: str
    ) -> str:
        """Hand back a fixed authorize URL."""
        return "https://idp.example/authorize?state=test"


def _callback(*, client: TestClient):
    """Run the stub provider's callback without following its redirect."""
    return client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)


def _link(*, client: TestClient, password: str, ticket: str):
    """Redeem *ticket* with *password*."""
    return client.post("/api/v1/auth/oidc/link", json={"password": password, "ticket": ticket})


def _ticket(*, client: TestClient) -> str:
    """The ticket a JSON callback answers link_required with."""
    return _callback(client=client).json()["link_ticket"]


@pytest.fixture
def linkable(app: FastAPI, client: TestClient) -> FastAPI:
    """Trust the stub provider for example.test, give its g1 a role and store the local kaz holding the email."""
    serve_provider(app)
    app.state.oidc_provider_registry.update("stub", trusted_email_domains=["example.test"])
    app.state.group_store.create(
        "stub-viewers", ["data_viewer"], source_provider="stub", source_id="g1"
    )
    app.state.account_store.create("kaz", _PASSWORD, email=_EMAIL)
    app.state.oidc_rp = _VerifiedOidcRp()
    return app


class TestCallbackHoldsTheLink:
    def test_json(self, client: TestClient, linkable: FastAPI):
        resp = _callback(client=client)
        body = resp.json()
        assert (resp.status_code, body["code"], body["account"], "link_ticket" in body) == (
            409,
            "link_required",
            "kaz",
            True,
        )

    def test_writes_nothing(self, client: TestClient, linkable: FastAPI):
        _callback(client=client)
        assert linkable.state.account_store.get(_SUBJECT) is None

    def test_browser(self, client: TestClient, linkable: FastAPI):
        client.get(
            "https://testserver/api/v1/auth/oidc/stub/login",
            params={"redirect": "false", "return_to": "/login/oidc?login_nonce=n1"},
        )
        resp = _callback(client=client)
        location = urlsplit(resp.headers["location"])
        fields = parse_qs(location.fragment)
        assert (
            resp.status_code,
            location.path,
            fields["error"],
            fields["account"],
            "link_ticket" in fields,
            "access_token" in fields,
        ) == (303, "/login/oidc", ["link_required"], ["kaz"], True, False)


class TestLink:
    def test_signs_in_as_the_account(self, client: TestClient, linkable: FastAPI):
        resp = _link(client=client, password=_PASSWORD, ticket=_ticket(client=client))
        bearer = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        me = client.get("/api/v1/auth/me", headers=bearer).json()
        assert (resp.status_code, me["user_id"], me["roles"]) == (200, "kaz", ["data_viewer"])

    def test_the_next_login_needs_no_password(self, client: TestClient, linkable: FastAPI):
        _link(client=client, password=_PASSWORD, ticket=_ticket(client=client))
        resp = _callback(client=client)
        bearer = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        me = client.get("/api/v1/auth/me", headers=bearer).json()
        assert (resp.status_code, me["user_id"]) == (200, "kaz")

    def test_the_local_password_keeps_working(self, client: TestClient, linkable: FastAPI):
        _link(client=client, password=_PASSWORD, ticket=_ticket(client=client))
        resp = client.post("/api/v1/auth/login", json={"password": _PASSWORD, "username": "kaz"})
        assert (resp.status_code, resp.json()["roles"]) == (200, ["data_viewer"])

    def test_a_wrong_password_links_nothing(self, client: TestClient, linkable: FastAPI):
        resp = _link(client=client, password="not-the-password", ticket=_ticket(client=client))
        assert (
            resp.status_code,
            resp.json()["code"],
            linkable.state.account_store.get(_SUBJECT),
        ) == (
            401,
            "unauthorized",
            None,
        )

    @pytest.mark.parametrize("ticket", ["not-a-token", "expired", "another-audience"])
    def test_an_unusable_ticket(self, client: TestClient, linkable: FastAPI, ticket: str):
        authority = linkable.state.jwt_authority
        tickets = {
            "another-audience": authority.sign(claims={"aud": "dfe-hyperdx", "account": "kaz"}),
            "expired": authority.sign(
                claims={"aud": LINK_TICKET_AUDIENCE, "account": "kaz"},
                expires_delta=timedelta(minutes=-10),
            ),
            "not-a-token": "not-a-token",
        }
        resp = _link(client=client, password=_PASSWORD, ticket=tickets[ticket])
        assert (resp.status_code, resp.json()["code"]) == (401, "link_ticket_invalid")

    def test_withdrawn_trust_refuses_the_ticket(self, client: TestClient, linkable: FastAPI):
        ticket = _ticket(client=client)
        linkable.state.oidc_provider_registry.update("stub", trusted_email_domains=[])
        resp = _link(client=client, password=_PASSWORD, ticket=ticket)
        assert (resp.status_code, resp.json()["code"]) == (401, "link_stale")

    def test_the_ticket_is_no_bearer_token(self, client: TestClient, linkable: FastAPI):
        bearer = {"Authorization": f"Bearer {_ticket(client=client)}"}
        assert client.get("/api/v1/auth/me", headers=bearer).status_code == 401


class _ManyOidcRp(_VerifiedOidcRp):
    """An RP stub that answers each provider's callback with the subject the test gives it."""

    def __init__(self) -> None:
        """Start with no provider signing anyone in."""
        self.identities: dict[str, NormalizedIdentity] = {}

    def has_provider(self, name: str) -> bool:
        """Serve the providers the test has given an identity."""
        return name in self.identities

    async def handle_callback(self, provider: str, request: object) -> NormalizedIdentity:
        """Answer with *provider*'s current identity."""
        return self.identities[provider]


class TestASecondSubjectFromOneProvider:
    @pytest.fixture
    def rp(self, app: FastAPI, client: TestClient) -> _ManyOidcRp:
        """Serve ``stub`` and ``stub-2``, with ``stub``'s g1 linked to a group with a role."""
        for name in ("stub", "stub-2"):
            serve_provider(app, name)
        app.state.group_store.create(
            "stub-viewers", ["data_viewer"], source_provider="stub", source_id="g1"
        )
        app.state.oidc_rp = _ManyOidcRp()
        return app.state.oidc_rp

    @staticmethod
    def _sign_in(
        *, client: TestClient, rp: _ManyOidcRp, subject: str, email: str = _EMAIL, via: str = "stub"
    ):
        """Run *via*'s real callback route as *subject* and return the answer."""
        rp.identities[via] = NormalizedIdentity(
            email=email, email_verified=True, groups=["g1"], subject=subject
        )
        client.cookies.clear()
        return client.get(
            f"https://testserver/api/v1/auth/oidc/{via}/callback", follow_redirects=False
        )

    @staticmethod
    def _me(*, client: TestClient, signed_in) -> str:
        """The account the answer's token is a session of."""
        bearer = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}
        return client.get("/api/v1/auth/accounts/me", headers=bearer).json()["username"]

    def test_it_gets_a_plain_401_and_no_account(
        self, app: FastAPI, client: TestClient, rp: _ManyOidcRp
    ):
        assert self._sign_in(client=client, rp=rp, subject="sub-1").status_code == 200
        before = app.state.account_store.list()

        refused = self._sign_in(client=client, rp=rp, subject="sub-2")

        body = refused.json()
        assert (refused.status_code, body["code"], body["detail"]) == (
            401,
            "unauthorized",
            "OIDC login refused",
        )
        assert "dfe_token" not in refused.cookies
        assert app.state.account_store.list() == before
        returning = self._sign_in(client=client, rp=rp, subject="sub-1")
        assert self._me(client=client, signed_in=returning) == "sub-1"

    def test_another_provider_still_links(self, client: TestClient, rp: _ManyOidcRp):
        self._sign_in(client=client, rp=rp, subject="sub-1")

        linked = self._sign_in(client=client, rp=rp, subject="sub-2", via="stub-2")

        assert self._me(client=client, signed_in=linked) == "sub-1"

    def test_a_password_does_not_link_it(self, app: FastAPI, client: TestClient, rp: _ManyOidcRp):
        app.state.account_store.create("kaz", _PASSWORD, email=_EMAIL)
        tickets = [
            self._sign_in(client=client, rp=rp, subject=subject).json()["link_ticket"]
            for subject in ("sub-1", "sub-2")
        ]
        assert _link(client=client, password=_PASSWORD, ticket=tickets[0]).status_code == 200

        refused = _link(client=client, password=_PASSWORD, ticket=tickets[1])

        assert (refused.status_code, refused.json()["code"]) == (401, "unauthorized")
        assert [i.subject for i in app.state.account_store.get("kaz").identities] == ["sub-1"]

    def test_unlinking_the_old_sign_in_lets_the_new_one_link(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        rp: _ManyOidcRp,
    ):
        app.state.group_store.create(
            "stub-2-viewers", ["data_viewer"], source_provider="stub-2", source_id="g1"
        )
        self._sign_in(client=client, rp=rp, subject="sub-1", via="stub-2")
        self._sign_in(client=client, rp=rp, subject="old")
        assert self._sign_in(client=client, rp=rp, subject="new").status_code == 401

        unlinked = client.delete(
            "/api/v1/auth/accounts/sub-1/identities/old", headers=admin_headers
        )

        assert unlinked.status_code == 204, unlinked.text
        linked = self._sign_in(client=client, rp=rp, subject="new")
        assert self._me(client=client, signed_in=linked) == "sub-1"

    def test_deleting_the_account_lets_the_new_subject_start_again(
        self, admin_headers: dict[str, str], client: TestClient, rp: _ManyOidcRp
    ):
        self._sign_in(client=client, rp=rp, subject="old")

        deleted = client.delete("/api/v1/auth/accounts/old", headers=admin_headers)

        assert deleted.status_code == 204, deleted.text
        created = self._sign_in(client=client, rp=rp, subject="new")
        assert self._me(client=client, signed_in=created) == "new"

    def test_an_email_an_admin_sets_again_lets_a_new_provider_link(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        rp: _ManyOidcRp,
    ):
        self._sign_in(client=client, rp=rp, subject="old")
        app.state.account_store.update("old", email_verified=None)
        held = self._sign_in(client=client, rp=rp, subject="new", via="stub-2")
        assert (held.status_code, held.json()["code"]) == (401, "email_held")

        # Only a changed address is vouched for, and matching ignores case.
        saved = client.put(
            "/api/v1/auth/accounts/old", headers=admin_headers, json={"email": _EMAIL.title()}
        )
        assert saved.status_code == 200, saved.text

        linked = self._sign_in(client=client, rp=rp, subject="new", via="stub-2")
        assert self._me(client=client, signed_in=linked) == "old"


class TestReplacingAnAppRegistration:
    """The steps in docs/control-plane/rbac-sign-in.md, run in order over the API."""

    PEOPLE = {
        "hal": ["g-staff"],
        "ivy": ["g-admin"],
        "leaver": ["g-admin"],
        "mia": ["g-admin"],
        "sam": ["g-staff"],
        "vic": ["g-staff"],
    }

    @pytest.fixture
    def rp(self, app: FastAPI, client: TestClient, admin_headers: dict[str, str]) -> _ManyOidcRp:
        """Everyone signed in through ``stub``: ivy an admin through its group, hal one by hand, sam from SCIM."""
        serve_provider(app)
        groups = app.state.group_store
        groups.create("idp-admins", ["admin"], source_provider="stub", source_id="g-admin")
        groups.create("idp-staff", ["data_viewer"], source_provider="stub", source_id="g-staff")
        self._bind(app, {SCIM_SOURCE_PROVIDER: "stub"})
        user = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "sam"}
        assert client.post("/api/v1/scim/v2/Users", json=user, headers=admin_headers).is_success
        rp = _ManyOidcRp()
        app.state.oidc_rp = rp
        for person in self.PEOPLE:
            assert self._sign_in(client, rp, person, via="stub")["username"] == person
        groups.add_member("dfe-admins", "hal")
        # kit is a local account that signs in through stub as well, and has lost its email since.
        app.state.account_store.create("kit", _PASSWORD, email="kit@example.test")
        ticket = self._sign_in(client, rp, "kit", subject="old-kit", via="stub")["link_ticket"]
        assert _link(client=client, password=_PASSWORD, ticket=ticket).status_code == 200
        app.state.account_store.update("kit", email="", email_verified=False)
        app.state.account_store.update("hal", email_verified=None)
        return rp

    @staticmethod
    def _bind(app: FastAPI, bindings: dict[str, str]) -> None:
        """Start the sign-in half again on *bindings*, as an engine restart does."""
        app.state.settings.auth.source_provider_bindings = bindings
        app.state.jit_provisioner = JitProvisioner(
            app.state.account_store, app.state.group_store, source_provider_bindings=bindings
        )

    def _sign_in(
        self,
        client: TestClient,
        rp: _ManyOidcRp,
        person: str,
        *,
        address: str = "",
        subject: str = "",
        via: str,
    ) -> dict:
        """Sign *person* in over the real callback, and return their account and token, or the refusal."""
        rp.identities[via] = NormalizedIdentity(
            email=f"{address or person}@example.test",
            email_verified=True,
            groups=self.PEOPLE.get(person, ["g-staff"]),
            subject=subject or person,
        )
        client.cookies.clear()
        answer = client.get(
            f"https://testserver/api/v1/auth/oidc/{via}/callback", follow_redirects=False
        )
        if answer.status_code != 200:
            return answer.json()
        bearer = {"Authorization": f"Bearer {answer.json()['access_token']}"}
        return {**client.get("/api/v1/auth/accounts/me", headers=bearer).json(), "bearer": bearer}

    @staticmethod
    def _repoint(client: TestClient, headers: dict[str, str]) -> list[int]:
        """Point every group ``stub`` links at ``stub-2``, and return each answer's status."""
        return [
            client.put(
                f"/api/v1/auth/groups/{name}",
                headers=headers,
                json={"source_id": source_id, "source_provider": "stub-2"},
            ).status_code
            for name, source_id in (("idp-admins", "g-admin"), ("idp-staff", "g-staff"))
        ]

    @staticmethod
    def _switch_off(client: TestClient, headers: dict[str, str]) -> int:
        """Disable ``stub`` and return the answer's status."""
        return client.put(
            "/api/v1/auth/oidc-providers/stub", headers=headers, json={"enabled": False}
        ).status_code

    @staticmethod
    def _add_provider(client: TestClient, headers: dict[str, str]) -> int:
        """Create ``stub-2`` trusting the same domain, and return the answer's status."""
        body = {
            "client_id": "new-registration",
            "issuer": "https://idp.example",
            "name": "stub-2",
            "trusted_email_domains": ["example.test"],
            "type": "generic",
        }
        return client.post("/api/v1/auth/oidc-providers", headers=headers, json=body).status_code

    def test_the_documented_steps_move_everyone_to_their_own_account(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        rp: _ManyOidcRp,
    ):
        accounts = "/api/v1/auth/accounts"
        # 1. Clear old addresses. The leaver's belongs to a new hire, and so does the one mia had.
        assert client.delete(f"{accounts}/leaver", headers=admin_headers).status_code == 204
        saved = client.put(
            f"{accounts}/mia", headers=admin_headers, json={"email": "mia.lee@example.test"}
        )
        assert saved.status_code == 200, saved.text
        # 2. admin_headers is the local admin's session.
        # 3. Fix unverified emails.
        listed = client.get(accounts, headers=admin_headers).json()["items"]
        unverified = [
            row
            for row in listed
            if row["email_verified"] is not True
            and "stub" in {row["oidc_id"], *(entry["provider"] for entry in row["identities"])}
        ]
        assert [(row["username"], row["email"]) for row in unverified] == [
            ("hal", "hal@example.test"),
            ("kit", ""),
        ]
        blank = client.put(f"{accounts}/kit", headers=admin_headers, json={"email": ""})
        assert blank.status_code == 422
        for row in unverified:
            saved = client.put(
                f"{accounts}/{row['username']}",
                headers=admin_headers,
                json={"email": row["email"].title() or f"{row['username']}@example.test"},
            )
            assert saved.status_code == 200, saved.text
        # 4. Create the new provider.
        assert self._add_provider(client, admin_headers) == 201
        app.state.oidc_rp = rp
        # 5. Repoint the binding.
        self._bind(app, {SCIM_SOURCE_PROVIDER: "stub-2"})
        # 6. One admin signs in through the new provider.
        ivy = self._sign_in(client, rp, "ivy", subject="new-ivy", via="stub-2")
        assert (ivy["username"], ivy["admin"]) == ("ivy", True)
        # 7. Repoint the groups.
        assert self._repoint(client, admin_headers) == [200, 200]
        # 8. Turn the old provider off.
        assert self._switch_off(client, admin_headers) == 200
        app.state.oidc_rp = rp

        landed = {
            person: self._sign_in(client, rp, person, subject=f"new-{person}", via="stub-2")
            for person in ("hal", "ivy", "sam", "vic")
        }
        assert {p: (me["username"], me["groups"]) for p, me in landed.items()} == {
            "hal": ("hal", ["dfe-admins", "idp-staff"]),
            "ivy": ("ivy", ["idp-admins"]),
            "sam": ("sam", ["idp-staff"]),
            "vic": ("vic", ["idp-staff"]),
        }
        mia = self._sign_in(client, rp, "mia", address="mia.lee", subject="new-mia", via="stub-2")
        assert (mia["username"], mia["groups"]) == ("mia", ["idp-admins"])
        ticket = self._sign_in(client, rp, "kit", subject="new-kit", via="stub-2")["link_ticket"]
        assert _link(client=client, password=_PASSWORD, ticket=ticket).status_code == 200
        kit = self._sign_in(client, rp, "kit", subject="new-kit", via="stub-2")
        assert kit["username"] == "kit"
        for number, address in enumerate(("leaver", "mia")):
            subject = f"new-hire-{number}"
            hire = self._sign_in(client, rp, "hire", address=address, subject=subject, via="stub-2")
            assert (hire["username"], hire["groups"]) == (subject, ["idp-staff"])

    def test_a_disabled_account_still_holds_its_address(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, rp: _ManyOidcRp
    ):
        """Why an account is deleted, not disabled, when its address has a new owner."""
        assert self._add_provider(client, admin_headers) == 201
        app.state.oidc_rp = rp
        app.state.account_store.update("leaver", enabled=False)

        held = self._sign_in(client, rp, "hire", address="leaver", subject="n", via="stub-2")

        assert (held["status"], held["code"]) == (401, "account_disabled")

    def test_an_admin_of_the_old_provider_cannot_finish(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, rp: _ManyOidcRp
    ):
        """Why a local admin runs the steps."""
        assert self._add_provider(client, admin_headers) == 201
        app.state.oidc_rp = rp
        ivy = self._sign_in(client, rp, "ivy", via="stub")["bearer"]
        client.cookies.clear()

        assert self._repoint(client, ivy)[0] == 200
        assert self._switch_off(client, ivy) == 403

    def test_binding_the_old_name_to_the_new_one_turns_everyone_away(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, rp: _ManyOidcRp
    ):
        assert self._add_provider(client, admin_headers) == 201
        app.state.oidc_rp = rp
        self._bind(app, {"stub": "stub-2"})

        refused = self._sign_in(client, rp, "vic", subject="new-vic", via="stub-2")

        assert (refused["status"], refused["code"]) == (401, "unauthorized")
