#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_scim.py
#  Purpose:      Tests for the SCIM 2.0 provisioning face over the account/group stores
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for /api/v1/scim/v2 (SCIM 2.0 Users/Groups + discovery).

Covers:
  - pure mapper round-trips (Account<->User, Group<->Group)
  - User CRUD via TestClient, verifying it lands in the AccountStore
  - Group CRUD via TestClient, verifying it lands in the GroupStore
  - PATCH deprovision (active=false) + group membership PATCH
  - the protected-name floor: every write route refuses a recovery credential
  - discovery endpoints (ServiceProviderConfig / ResourceTypes / Schemas)
"""

import json
import secrets

import pytest

from dfe_engine.auth.accounts import Account, AccountStore, LinkedIdentity
from dfe_engine.auth.bootstrap import MIN_ADMIN_PASSWORD_LENGTH
from dfe_engine.auth.breakglass import GROUP as RECOVERY_GROUP
from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS
from dfe_engine.auth.groups import Group
from dfe_engine.auth.scim_mapping import (
    account_to_scim_user,
    asks_only_to_disable,
    group_to_scim_group,
    scim_group_to_group_fields,
    scim_user_to_account_fields,
)
from tests.support.accounts import session_token
from tests.support.failing_stores import StampFailingAccountStore
from tests.support.present import present
from tests.support.racing_stores import RacingAccountStore

BASE = "/api/v1/scim/v2"

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"


# U+0085 comes back from a YAML file as a space, and a lone surrogate has no UTF-8 form.
_UNSTORABLE = ["a\x85b", "\x85", "a\ud800b"]


def _send(client, headers, method: str, path: str, body: dict):
    """Send *body* with its odd characters escaped, which the client's own JSON encoder refuses."""
    return client.request(
        method,
        f"{BASE}{path}",
        content=json.dumps(body),
        headers={**headers, "Content-Type": "application/json"},
    )


# -- Pure mapper round-trips ----------------------------------


class TestMapperRoundTrips:
    def test_account_to_user_to_fields(self):
        account = Account(
            username="alice",
            password_hash="x",
            enabled=False,
            groups=["admins"],
            external_id="ext-42",
            created_at="2026-07-01T00:00:00+00:00",
            updated_at="2026-07-02T00:00:00+00:00",
        )
        user = account_to_scim_user(account, groups=["admins"])
        assert user.user_name == "alice"
        assert user.id == "alice"
        assert user.active is False
        assert user.external_id == "ext-42"
        assert [m.value for m in present(user.groups)] == ["admins"]

        fields = scim_user_to_account_fields(user)
        assert fields["scim_user_name"] == "alice"
        assert fields["enabled"] is False
        assert fields["external_id"] == "ext-42"
        assert fields["source_provider"] == "scim"

    def test_user_active_defaults_true_when_absent(self):
        from scim2_models import User as ScimUser

        # scim2-models fills `schemas` from `__schema__` in a before-validator ty cannot see.
        fields = scim_user_to_account_fields(ScimUser(user_name="bob"))  # ty: ignore[missing-argument]
        assert fields["enabled"] is True

    def test_group_to_scim_to_fields(self):
        group = Group(
            name="engineers", members=["alice", "bob"], source_provider="scim", source_id="g-7"
        )
        scim_group = group_to_scim_group(group)
        assert scim_group.display_name == "engineers"
        assert scim_group.id == "engineers"
        assert scim_group.external_id == "g-7"
        assert [m.value for m in present(scim_group.members)] == ["alice", "bob"]

        fields = scim_group_to_group_fields(scim_group)
        assert fields["name"] == "engineers"
        assert fields["members"] == ["alice", "bob"]
        assert fields["source_id"] == "g-7"
        assert fields["source_provider"] == "scim"


_OFF = {"op": "Replace", "path": "active", "value": "False"}
_ON = {"op": "Replace", "path": "active", "value": True}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"Operations": [_OFF]}, True),
        ({"Operations": [None, 3, _OFF]}, True),
        ({"operations": [{"OP": "add", "Path": f"{USER_SCHEMA}:active", "Value": False}]}, True),
        ({"Operations": [{"op": "replace", "value": {"active": False, "name": "x"}}]}, True),
        ({"active": False, "Active": "False"}, True),
        ({"Operations": [_OFF, _ON]}, False),
        ({"Operations": [_ON, _OFF]}, False),
        ({"Operations": [_OFF, {"op": "replace", "value": [{"active": True}]}]}, False),
        ({"Operations": [_OFF, {"op": "replace", "path": "active.value", "value": True}]}, False),
        ({"active": False, USER_SCHEMA: {"active": True}}, False),
        ({"Operations": [{**_OFF, "op": "Remove"}]}, False),
        ({"Operations": [{**_OFF, "value": 0}]}, False),
        ({"Operations": [{**_OFF, "path": "activeSince"}]}, False),
        ({"Operations": [{**_OFF, "path": 'emails[type eq "work"].active'}]}, False),
        ({"Operations": [{**_OFF, "path": "name", "value": {"active": False}}]}, False),
        ({"Operations": "x", "active": False}, False),
        ({"active": [True, False]}, False),
        ({"active": False, "Active": True}, False),
        ({"name": {"active": False}}, False),
        ({"userName": "x"}, False),
        ([_OFF], False),
        ("active", False),
        (None, False),
    ],
)
def test_asks_only_to_disable(body: object, expected: bool):
    assert asks_only_to_disable(body) is expected


def _patch_leaver(client, headers, *operations: dict):
    """PATCH the enabled user leaver with *operations*, each a replace unless it says otherwise."""
    user = {"schemas": [USER_SCHEMA], "userName": "leaver"}
    client.post(f"{BASE}/Users", json=user, headers=headers)
    body = {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "replace", **o} for o in operations]}
    return client.patch(f"{BASE}/Users/leaver", json=body, headers=headers)


def _send_active(client, headers, *, form: str, value: object, name: str = "active"):
    """Send ``active`` for the user leaver as one SCIM form does. All but a create start from it enabled."""
    user = {"schemas": [USER_SCHEMA], "userName": "leaver"}
    if form == "create":
        return client.post(f"{BASE}/Users", json={**user, name: value}, headers=headers)
    client.post(f"{BASE}/Users", json=user, headers=headers)
    if form == "put":
        return client.put(f"{BASE}/Users/leaver", json={**user, name: value}, headers=headers)
    operation = {"op": "Replace", "path": name, "value": value}
    if form == "patch-value":
        operation = {"op": "Replace", "value": {name: value}}
    body = {"schemas": [PATCH_SCHEMA], "Operations": [operation]}
    return client.patch(f"{BASE}/Users/leaver", json=body, headers=headers)


# -- User CRUD via the API ------------------------------------


class TestScimUsers:
    def test_create_user_lands_in_store(self, app, client, admin_headers):
        resp = client.post(
            f"{BASE}/Users",
            json={
                "schemas": [USER_SCHEMA],
                "userName": "scim-alice",
                "externalId": "okta-1",
                "active": True,
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["userName"] == "scim-alice"
        assert body["id"] == "scim-alice"
        assert body["externalId"] == "okta-1"
        assert body["active"] is True
        assert USER_SCHEMA in body["schemas"]
        assert resp.headers["content-type"].startswith("application/scim+json")

        # Verify it actually persisted to the AccountStore (gitops YAML).
        account = app.state.account_store.get("scim-alice")
        assert account is not None
        assert account.enabled is True
        assert account.external_id == "okta-1"
        assert account.source_provider == "scim"

    def test_a_password_under_the_floor_is_treated_as_not_sent(
        self, app, client, admin_headers, audit_events
    ):
        short = secrets.token_urlsafe(16)[: MIN_ADMIN_PASSWORD_LENGTH - 1]
        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "scim-short", "password": short},
            headers=admin_headers,
        )
        assert resp.status_code == 201, resp.text
        assert not app.state.account_store.verify_password("scim-short", short)
        (warned,) = [e for e in audit_events if "password under the minimum" in e["event"]]
        assert warned["account"] == "scim-short"
        (created,) = [e for e in audit_events if e["event"] == "auth.account.created"]
        assert created["target_user"] == "scim-short"
        assert "not stored" in created["details"]["ignored"]
        assert short not in f"{resp.text}{audit_events}"

    def test_a_password_at_the_floor_is_stored(self, app, client, admin_headers):
        at_floor = secrets.token_urlsafe(16)[:MIN_ADMIN_PASSWORD_LENGTH]
        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "scim-floor", "password": at_floor},
            headers=admin_headers,
        )
        assert resp.status_code == 201, resp.text
        assert app.state.account_store.verify_password("scim-floor", at_floor)

    def test_create_duplicate_returns_409(self, client, admin_headers):
        payload = {"schemas": [USER_SCHEMA], "userName": "dup-user"}
        client.post(f"{BASE}/Users", json=payload, headers=admin_headers)
        resp = client.post(f"{BASE}/Users", json=payload, headers=admin_headers)
        assert resp.status_code == 409
        assert resp.json()["scimType"] == "uniqueness"

    def test_a_name_taken_after_the_lookup_is_still_a_409(self, app, client, admin_headers):
        """Another replica creates the user between this request's lookup and its create."""
        replica = app.state.account_store
        replica.create("scim-racer", "", groups=[])
        app.state.account_store = RacingAccountStore(replica._dir, blind_to="scim-racer")

        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "scim-racer", "externalId": "okta-9"},
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["scimType"] == "uniqueness"
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert replica.get("scim-racer").external_id == ""

    @pytest.mark.parametrize(
        ("user_name", "stem", "hashed"),
        [
            ("Jane.Doe@Example.com", "jane-doe-example-com", False),
            ("../evil", "evil", False),
            ("jos\u00e9 o'neil#ext", "jos--o-neil-ext", False),
            # A name with this ending reads as a soft-deleted account's.
            ("jane-deleted", "jane-deleted", True),
            ("viewer!", "viewer", True),
        ],
    )
    def test_the_id_is_a_safe_name_beside_the_user_name(
        self, app, client, admin_headers, user_name, stem, hashed
    ):
        body = {"schemas": [USER_SCHEMA], "userName": user_name}

        resp = client.post(f"{BASE}/Users", json=body, headers=admin_headers)

        assert resp.status_code == 201, resp.text
        user_id = resp.json()["id"]
        assert (user_id.rpartition("-")[0] if hashed else user_id) == stem
        assert resp.json()["userName"] == user_name
        assert app.state.account_store.get(user_id).scim_user_name == user_name
        again = client.post(f"{BASE}/Users", json=body, headers=admin_headers)
        assert (again.status_code, again.json()["scimType"]) == (409, "uniqueness")
        query = {"filter": f'userName eq "{user_name}"'}
        found = client.get(f"{BASE}/Users", params=query, headers=admin_headers).json()
        assert [user["id"] for user in found["Resources"]] == [user_id]

    @pytest.mark.parametrize("text", _UNSTORABLE, ids=ascii)
    @pytest.mark.parametrize("field", ["userName", "externalId"])
    @pytest.mark.parametrize("route", ["POST /Users", "PUT /Users/viewer", "PATCH /Users/viewer"])
    def test_text_the_store_cannot_keep_is_an_invalid_value(
        self, app, client, admin_headers, route, field, text
    ):
        method, path = route.split()
        body = {"schemas": [USER_SCHEMA], "userName": "new", field: text}
        if method == "PATCH":
            operation = {"op": "replace", "path": field, "value": text}
            body = {"schemas": [PATCH_SCHEMA], "Operations": [operation]}
        before = app.state.account_store.list()

        resp = _send(client, admin_headers, method, path, body)

        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert field in resp.json()["detail"]
        assert app.state.account_store.list() == before

    @pytest.mark.parametrize("text", _UNSTORABLE, ids=ascii)
    def test_a_put_that_disables_gets_past_text_the_store_cannot_keep(
        self, app, client, admin_headers, text
    ):
        body = {"schemas": [USER_SCHEMA], "userName": "viewer", "externalId": text, "active": False}

        resp = _send(client, admin_headers, "PUT", "/Users/viewer", body)

        assert resp.status_code == 200, resp.text
        account = present(app.state.account_store.get("viewer"))
        assert (account.enabled, account.external_id) == (False, "")

    def test_a_refusal_names_an_attribute_with_no_utf8_form(self, client, admin_headers):
        body = {"schemas": [USER_SCHEMA], "userName": "new", "activex\ud800": "x"}

        resp = _send(client, admin_headers, "POST", "/Users", body)

        assert resp.status_code == 400, resp.text
        assert "activex\\ud800" in resp.json()["detail"]

    @pytest.mark.parametrize("user_name", ["@@@", "a" * 129])
    def test_a_user_name_no_account_can_have_is_an_invalid_value(
        self, app, client, admin_headers, user_name
    ):
        before = [a.username for a in app.state.account_store.list()]

        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": user_name},
            headers=admin_headers,
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert [a.username for a in app.state.account_store.list()] == before

    def test_a_password_longer_than_the_hash_takes_is_an_invalid_value(
        self, app, client, admin_headers
    ):
        """bcrypt refuses more than 72 bytes rather than silently truncating."""
        password = "x" * 73

        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "scim-long-pw", "password": password},
            headers=admin_headers,
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert password not in resp.text
        assert app.state.account_store.get("scim-long-pw") is None

    def test_a_store_fault_answers_in_the_scim_envelope(self, app, client, admin_headers):
        """An IdP reads the RFC 7644 envelope on every status, a 500 included."""
        app.state.account_store = StampFailingAccountStore(app.state.account_store._dir)

        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "scim-fault"},
            headers=admin_headers,
        )

        assert resp.status_code == 500, resp.text
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert resp.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
        assert "No space left" not in resp.text

    def test_a_store_fault_leaves_no_account_and_the_retry_provisions_it(
        self, app, client, admin_headers
    ):
        """A half-made account would read as a local one and turn the IdP's retry into a 409."""
        healthy = app.state.account_store
        app.state.account_store = StampFailingAccountStore(healthy._dir)
        payload = {"schemas": [USER_SCHEMA], "userName": "scim-fault", "externalId": "okta-7"}

        failed = client.post(f"{BASE}/Users", json=payload, headers=admin_headers)
        left_behind = healthy.get("scim-fault")
        app.state.account_store = healthy
        retried = client.post(f"{BASE}/Users", json=payload, headers=admin_headers)

        assert failed.status_code == 500, failed.text
        assert left_behind is None
        assert retried.status_code == 201, retried.text
        account = healthy.get("scim-fault")
        assert (account.external_id, account.source_provider) == ("okta-7", "scim")

    def test_an_empty_account_file_is_no_account(self, app, client, admin_headers):
        store = app.state.account_store
        (store._dir / "once.yaml").touch()
        body = {"schemas": [USER_SCHEMA], "userName": "once"}

        def send(method: str, path: str, json: object = None) -> int:
            return client.request(
                method, f"{BASE}/{path}", json=json, headers=admin_headers
            ).status_code

        assert [send("GET", "Users"), send("GET", "Users/once")] == [200, 404]
        assert [send("POST", "Users", body), send("POST", "Users", body)] == [201, 409]
        assert store.get("once").scim_user_name == "once"

    @pytest.mark.parametrize("active", [True, False])
    def test_a_create_is_one_write(self, app, client, admin_headers, active):
        """An engine that dies after it leaves the account as the IdP sent it, off when it said off."""
        writes = []

        class OneWrite(AccountStore):
            def _write_new(self, path, account):
                writes.append(account)
                super()._write_new(path, account)

            def _write(self, path, account):
                writes.append(account)
                super()._write(path, account)

        app.state.account_store = OneWrite(app.state.account_store._dir)
        emails = [{"type": "work", "value": "w@example.com"}]
        body = {"schemas": [USER_SCHEMA], "userName": "once", "active": active}
        body |= {"externalId": "e-1", "emails": emails}

        resp = client.post(f"{BASE}/Users", json=body, headers=admin_headers)

        assert resp.status_code == 201, resp.text
        (account,) = writes
        assert (account.enabled, bool(account.disabled_at)) == (active, not active)
        assert (account.source_provider, account.external_id) == ("scim", "e-1")
        assert (account.email, account.email_verified) == ("w@example.com", True)
        assert app.state.account_store.get("once") == account

    @pytest.mark.parametrize(
        ("emails", "stored"),
        [
            pytest.param([{"type": "work", "value": "w@example.com"}], "w@example.com", id="work"),
            pytest.param(
                [{"type": "work", "value": "w@example.com"}, {"primary": True, "value": "p@x.com"}],
                "p@x.com",
                id="primary-first",
            ),
            pytest.param([{"type": "home", "value": "h@example.com"}], "", id="neither"),
            pytest.param([], "", id="empty"),
            pytest.param([{"type": "work", "value": "jane@corp.local"}], "", id="special-use"),
        ],
    )
    @pytest.mark.parametrize("method", ["POST", "PUT"])
    def test_the_primary_or_work_address_is_stored_vouched_for(
        self, app, client, admin_headers, audit_events, method, emails, stored
    ):
        store = app.state.account_store
        if method == "PUT":
            store.create("mail", "", email="old@example.com", email_verified=True)
        body = {"schemas": [USER_SCHEMA], "userName": "mail", "emails": emails}
        path = "Users" if method == "POST" else "Users/mail"

        resp = client.request(method, f"{BASE}/{path}", json=body, headers=admin_headers)

        assert resp.is_success, resp.text
        account = store.get("mail")
        assert (account.email, account.email_verified) == (stored, True if stored else None)
        unusable = [e for e in audit_events if "can't be stored" in e["event"]]
        assert [e["account"] for e in unusable] == (["mail"] if "local" in str(emails) else [])

    @pytest.mark.parametrize("emails", ["a@example.com", ["a@example.com"], [{"value": 1}]])
    def test_emails_in_no_known_form_are_refused(self, app, client, admin_headers, emails):
        body = {"schemas": [USER_SCHEMA], "userName": "mail", "emails": emails}
        resp = client.post(f"{BASE}/Users", json=body, headers=admin_headers)
        assert (resp.status_code, resp.json()["scimType"]) == (400, "invalidValue")
        assert app.state.account_store.get("mail") is None

    @pytest.mark.parametrize(
        ("operation", "changed"),
        [
            ({"path": "userName", "value": "new@x.com"}, {"scim_user_name": "new@x.com"}),
            ({"path": "externalId", "value": "e-2"}, {"external_id": "e-2"}),
            ({"op": "remove", "path": "externalId"}, {"external_id": ""}),
            ({"path": 'emails[type eq "work"].value', "value": "n@x.com"}, {"email": "n@x.com"}),
            (
                {"path": 'emails[type eq "work"]', "value": {"value": "n@x.com"}},
                {"email": "n@x.com"},
            ),
            ({"path": "emails[primary eq true].value", "value": "n@x.com"}, {"email": "n@x.com"}),
            (
                {"path": "emails", "value": [{"type": "work", "value": "n@x.com"}]},
                {"email": "n@x.com"},
            ),
            ({"op": "remove", "path": "emails"}, {"email": "", "email_verified": None}),
            ({"path": 'emails[type eq "home"].value', "value": "h@x.com"}, {}),
            ({"op": "add", "path": "emails", "value": [{"type": "home", "value": "h@x.com"}]}, {}),
            (
                {"value": {"userName": "n", 'emails[type eq "work"].value': "n@x.com"}},
                {"scim_user_name": "n", "email": "n@x.com"},
            ),
            ({"path": USER_SCHEMA, "value": {"externalId": "e-2"}}, {"external_id": "e-2"}),
            ({"value": {f"{USER_SCHEMA}:externalId": "e-2"}}, {"external_id": "e-2"}),
        ],
    )
    def test_patch_stores_what_it_says_it_did(self, app, client, admin_headers, operation, changed):
        before = self._mailed(app)

        resp = _patch_leaver(client, admin_headers, operation)

        assert resp.status_code == 200, resp.text
        after = app.state.account_store.get("leaver")
        stamped = {"updated_at": after.updated_at}
        assert after == before.model_copy(update={**changed, **stamped})
        assert (after.updated_at == before.updated_at) is (not changed)

    @staticmethod
    def _mailed(app) -> Account:
        store = app.state.account_store
        store.create("leaver", "", email="old@example.com", email_verified=True)
        return store.update("leaver", external_id="e-1", source_provider="scim")

    @pytest.mark.parametrize(
        "operation",
        [
            {"path": "userName", "value": ""},
            {"path": "userName", "value": 7},
            {"path": "userName", "value": "jane\n"},
            {"op": "remove", "path": "userName"},
            {"path": "externalId", "value": ["e-2"]},
            {"path": "emails", "value": "n@x.com"},
            {"path": "emails.value", "value": "n@x.com"},
            {"path": 'emails[value eq "old"]', "value": {"value": "n@x.com"}},
        ],
    )
    def test_patch_refuses_an_identity_it_cannot_store(self, app, client, admin_headers, operation):
        before = self._mailed(app)

        resp = _patch_leaver(client, admin_headers, operation)

        assert resp.status_code == 400, resp.text
        assert app.state.account_store.get("leaver") == before

        # A disable goes through without the changes that can't be made.
        off = {"path": "active", "value": False}
        for operations in ([off, operation], [operation, off]):
            app.state.account_store.update("leaver", enabled=True)
            resp = _patch_leaver(client, admin_headers, *operations)
            assert resp.status_code == 200, resp.text
            after = app.state.account_store.get("leaver")
            kept = ("scim_user_name", "external_id", "email", "email_verified")
            assert after.enabled is False
            assert [getattr(after, k) for k in kept] == [getattr(before, k) for k in kept]

    @pytest.mark.parametrize("method", ["PUT", "PATCH"])
    @pytest.mark.parametrize("content", ["{not: [yaml", "enabled: maybe\n"])
    def test_a_disable_gets_past_an_account_file_that_does_not_load(
        self, app, client, admin_headers, audit_events, method, content
    ):
        store = app.state.account_store
        self._mailed(app)
        (store._dir / "broken.yaml").write_text(content)
        emails = [{"type": "work", "value": "n@x.com"}]
        body = {"schemas": [USER_SCHEMA], "userName": "leaver", "active": False, "emails": emails}
        if method == "PATCH":
            values = {"active": False, 'emails[type eq "work"].value': "n@x.com"}
            operations = [{"op": "replace", "value": values}]
            body = {"schemas": [PATCH_SCHEMA], "Operations": operations}

        resp = client.request(method, f"{BASE}/Users/leaver", json=body, headers=admin_headers)

        assert (resp.status_code, resp.json()["active"]) == (200, False), resp.text
        after = store.get("leaver")
        assert (after.enabled, after.email, after.email_verified) == (False, "n@x.com", True)
        (event,) = [e for e in audit_events if e["event"] == "auth.account.updated"]
        changed = {"via": "scim", "fields": ["enabled", "email"], "enabled": False}
        if method == "PUT":
            changed["fields"] = ["enabled", "email", "external_id"]
        assert event["details"] == changed

    @pytest.mark.parametrize("content", ["{not: [yaml", "enabled: maybe\n"])
    def test_a_damaged_account_file_holds_up_only_its_own_name(
        self, app, client, admin_headers, content
    ):
        store = app.state.account_store
        before = self._mailed(app)
        (store._dir / "broken.yaml").write_text(content)

        def send(method: str, path: str, **fields: object):
            body = {"schemas": [USER_SCHEMA], **fields}
            return client.request(method, f"{BASE}/{path}", json=body, headers=admin_headers)

        made = send("POST", "Users", userName="joiner")
        assert made.status_code == 201, made.text
        listed = client.get(f"{BASE}/Users", headers=admin_headers)
        assert {"joiner", "leaver"} <= {user["id"] for user in listed.json()["Resources"]}

        files = sorted(store._dir.rglob("*.yaml"))
        assert send("POST", "Users", userName="Broken").is_error
        assert send("PUT", "Users/leaver", userName="broken", active=True).is_error
        assert sorted(store._dir.rglob("*.yaml")) == files
        assert store.get("leaver") == before

        off = send("PUT", "Users/leaver", userName="broken", active=False)
        assert (off.status_code, off.json()["active"]) == (200, False), off.text
        after = store.get("leaver")
        assert (after.enabled, after.scim_user_name) == (False, before.scim_user_name)

    def test_an_address_a_damaged_account_still_shows_is_not_vouched_for(
        self, app, client, admin_headers
    ):
        store = app.state.account_store
        (store._dir / "broken.yaml").write_text("email: W@example.com\nenabled: maybe\n")
        emails = [{"type": "work", "value": "w@example.com"}]
        body = {"schemas": [USER_SCHEMA], "userName": "joiner", "emails": emails}

        resp = client.post(f"{BASE}/Users", json=body, headers=admin_headers)

        assert resp.status_code == 201, resp.text
        joiner = store.get("joiner")
        assert (joiner.email, joiner.email_verified) == ("w@example.com", False)

    def test_a_delete_answers_204_beside_a_damaged_link_record(
        self, app, client, admin_headers, audit_events
    ):
        store = app.state.account_store
        self._mailed(app)
        link = LinkedIdentity(key="s-1", provider="idp", subject="s-1")
        store.change_identities("leaver", lambda _account: [link])
        (store._dir / "links").mkdir(exist_ok=True)
        (store._dir / "links" / "s-1.yaml").write_text("{not: [yaml")

        resp = client.delete(f"{BASE}/Users/leaver", headers=admin_headers)

        assert resp.status_code == 204, resp.text
        assert store.get("leaver") is None
        assert [e for e in audit_events if e["event"] == "auth.account.deleted"]

    @pytest.mark.parametrize("method", ["PUT", "PATCH"])
    def test_a_member_whose_account_takes_no_write_comes_out_of_a_group(
        self, app, client, admin_headers, method, monkeypatch
    ):
        store, groups = app.state.account_store, app.state.group_store
        for name in ("gone", "zed"):
            store.create(name, "p" * 14, groups=["team"])
        groups.create("team", [], members=["gone", "zed"])
        update = store.update

        def full_disk_for_gone(username: str, **fields: object) -> Account:
            if username == "gone":
                raise OSError(28, "No space left on device")
            return update(username, **fields)

        monkeypatch.setattr(store, "update", full_disk_for_gone)
        body = {"schemas": [GROUP_SCHEMA], "displayName": "team", "members": []}
        if method == "PATCH":
            body = {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "remove", "path": "members"}]}

        resp = client.request(method, f"{BASE}/Groups/team", json=body, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert groups.get("team").members == []
        assert store.get("zed").groups == []

    @pytest.mark.parametrize("method", ["PUT", "PATCH"])
    def test_a_taken_user_name_is_refused_but_never_stops_a_disable(
        self, app, client, admin_headers, method
    ):
        before = self._mailed(app)
        for active in (True, False):
            values = {"userName": "VIEWER", "active": active, "externalId": "e-1"}
            body = {"schemas": [USER_SCHEMA], **values}
            if method == "PATCH":
                operations = [{"op": "replace", "value": values}]
                body = {"schemas": [PATCH_SCHEMA], "Operations": operations}
            resp = client.request(method, f"{BASE}/Users/leaver", json=body, headers=admin_headers)
            assert resp.status_code == (409 if active else 200), resp.text
            account = app.state.account_store.get("leaver")
            assert (account.enabled, account.provisioned_name) == (active, before.username)

    def test_the_link_to_an_account_file_with_an_unsafe_name_is_escaped(
        self, app, client, admin_headers
    ):
        (app.state.account_store._dir / "jane doe#1.yaml").write_text("password_hash: '!'\n")
        listed = client.get(f"{BASE}/Users", headers=admin_headers).json()["Resources"]
        links = [u["meta"]["location"] for u in listed if u["id"] == "jane doe#1"]
        assert [link.rpartition("/")[2] for link in links] == ["jane%20doe%231"]

    def test_get_user(self, client, admin_headers):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "scim-get"},
            headers=admin_headers,
        )
        resp = client.get(f"{BASE}/Users/scim-get", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["userName"] == "scim-get"

    def test_get_missing_user_404(self, client, admin_headers):
        resp = client.get(f"{BASE}/Users/nope", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]

    def test_patch_deactivate(self, app, client, admin_headers):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "deprov", "active": True},
            headers=admin_headers,
        )
        resp = client.patch(
            f"{BASE}/Users/deprov",
            json={
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "replace", "path": "active", "value": False}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["active"] is False
        assert app.state.account_store.get("deprov").enabled is False

    @pytest.mark.parametrize("form", ["create", "put", "patch-path", "patch-value"])
    @pytest.mark.parametrize(
        ("value", "enabled"),
        [
            pytest.param(False, False, id="false"),
            pytest.param("False", False, id="entra-false"),
            pytest.param("fALSE", False, id="mixed-case-false"),
            pytest.param(True, True, id="true"),
            pytest.param("True", True, id="entra-true"),
        ],
    )
    def test_active_takes_a_boolean_or_its_name(
        self, app, client, admin_headers, form, value, enabled
    ):
        resp = _send_active(client, admin_headers, form=form, value=value)

        assert resp.status_code == (201 if form == "create" else 200), resp.text
        assert resp.json()["active"] is enabled
        assert app.state.account_store.get("leaver").enabled is enabled

    @pytest.mark.parametrize("form", ["create", "put", "patch-path", "patch-value"])
    @pytest.mark.parametrize(
        "value", ["", " False ", "no", "off", "0", "1", "disabled", 0, 1, None, [], {}]
    )
    def test_any_other_active_is_refused_and_changes_nothing(
        self, app, client, admin_headers, form, value
    ):
        resp = _send_active(client, admin_headers, form=form, value=value)

        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert resp.json()["detail"] == "active must be true or false"
        account = app.state.account_store.get("leaver")
        assert (account is None) if form == "create" else account.enabled

    @pytest.mark.parametrize("name", ["Active", "active ", "ac-tive", f"{USER_SCHEMA}:active"])
    def test_patch_finds_active_under_any_name_scim_gives_it(
        self, app, client, admin_headers, name
    ):
        """Attribute names ignore case and may carry their schema (RFC 7644 3.10)."""
        for form in ("patch-path", "patch-value"):
            resp = _send_active(client, admin_headers, form=form, name=name, value="False")
            assert resp.status_code == 200, resp.text
            assert app.state.account_store.get("leaver").enabled is False
            app.state.account_store.delete("leaver")

    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param({"value": False}, id="no-path-bare-value"),
            pytest.param({"value": "False"}, id="no-path-text"),
            pytest.param({"value": [{"active": False}]}, id="no-path-list"),
            pytest.param({"value": {USER_SCHEMA: {"active": False}}}, id="under-the-schema-name"),
            pytest.param({"value": {f"{USER_SCHEMA}:": {"active": False}}}, id="trailing-colon"),
            pytest.param({"value": {"active.value": False}}, id="value-sub-attribute"),
            pytest.param({"path": "active.value", "value": False}, id="path-sub-attribute"),
            pytest.param({"path": 'active[value eq "x"]', "value": False}, id="path-filter"),
            pytest.param(
                {"path": USER_SCHEMA, "value": [{"active": False}]}, id="schema-path-list"
            ),
            pytest.param(
                {"path": USER_SCHEMA, "value": {"active.value": False}}, id="schema-path-sub"
            ),
            pytest.param({"path": f"{USER_SCHEMA}:active.value", "value": False}, id="path-urn"),
            pytest.param({"op": "remove", "path": "active"}, id="remove"),
            pytest.param({"op": "Remove", "value": {"active": False}}, id="remove-no-path"),
        ],
    )
    def test_patch_never_ignores_an_attempt_at_active(self, app, client, admin_headers, operation):
        """Ignored with a 200, the IdP would record as disabled a person who still has access."""
        resp = _patch_leaver(client, admin_headers, operation)

        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert app.state.account_store.get("leaver").enabled is True

    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param({"path": "displayName", "value": "x"}, id="core"),
            pytest.param({"path": f"{USER_SCHEMA}:displayName", "value": "x"}, id="core-urn"),
            pytest.param({"path": USER_SCHEMA, "value": {"displayName": "x"}}, id="schema-path"),
            pytest.param({"value": {f"{USER_SCHEMA}:displayName": "x"}}, id="urn-key"),
            pytest.param({"value": {USER_SCHEMA: {"displayName": "x"}}}, id="under-the-schema"),
            pytest.param(
                {
                    "path": "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:manager",
                    "value": "x",
                },
                id="enterprise",
            ),
        ],
    )
    def test_patch_still_ignores_other_attributes(self, app, client, admin_headers, operation):
        """A 400 here would report errors to the IdP, which may then stop provisioning altogether."""
        store = app.state.account_store
        store.create("leaver", "")
        before = store.get("leaver")

        resp = _patch_leaver(client, admin_headers, operation)

        assert resp.status_code == 200, resp.text
        assert store.get("leaver") == before

    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param({"path": f"{USER_SCHEMA}:active", "value": "False"}, id="urn-path"),
            pytest.param({"path": USER_SCHEMA, "value": {"active": "False"}}, id="schema-path"),
        ],
    )
    def test_patch_reads_active_under_the_schema_name(self, app, client, admin_headers, operation):
        resp = _patch_leaver(client, admin_headers, operation)

        assert resp.status_code == 200, resp.text
        assert app.state.account_store.get("leaver").enabled is False

    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param({"path": "active", "value": True}, id="path"),
            pytest.param({"path": f"{USER_SCHEMA}:active", "value": "True"}, id="urn-path"),
            pytest.param({"path": USER_SCHEMA, "value": {"active": True}}, id="schema-path"),
        ],
    )
    def test_a_remove_never_enables(self, app, client, admin_headers, operation):
        store = app.state.account_store
        store.create("leaver", "")
        store.update("leaver", enabled=False)

        resp = _patch_leaver(client, admin_headers, {"op": "remove", **operation})

        assert resp.status_code == 400, resp.text
        assert store.get("leaver").enabled is False

    @pytest.mark.parametrize(
        ("method", "rejected"),
        [
            ("PATCH", {"path": "active", "value": "no"}),
            ("PATCH", {"path": "active", "value": 0}),
            ("PATCH", {"op": "remove", "path": "active"}),
            ("PATCH", {"path": "active.x"}),
            ("PATCH", {"path": "activeSince", "value": "x"}),
            ("PATCH", {"value": {"activeDirectoryId": "x"}}),
            ("PATCH", {"value": False}),
            ("PATCH", {"value": "x"}),
            ("PATCH", {"op": "remove"}),
            ("PATCH", {"op": "remove", "path": 'emails[value eq "o@x.com"]'}),
            ("PUT", {"activeSince": "x"}),
            ("PUT", {"emails": ["x"]}),
            ("PUT", {"emails": [{"value": 1}]}),
            ("PUT", {"phoneNumbers": "x"}),
            ("PUT", {"schemas": "x"}),
        ],
    )
    def test_a_rejected_body_still_disables(
        self, app, client, admin_headers, audit_events, method, rejected
    ):
        store = app.state.account_store
        before = self._mailed(app)

        def send(active: bool, *, last: bool = False):
            body = {"schemas": [USER_SCHEMA], "userName": "x", "active": active, **rejected}
            if method == "PATCH":
                operations = [{"op": "replace", "path": "active", "value": active}]
                operations.insert(0 if last else 1, {"op": "replace", **rejected})
                body = {"schemas": [PATCH_SCHEMA], "Operations": operations}
            return client.request(method, f"{BASE}/Users/leaver", json=body, headers=admin_headers)

        for last in (False, True):
            refused = send(True, last=last)
            assert refused.status_code == 400, refused.text
            assert store.get("leaver") == before

            resp = send(False, last=last)
            assert (resp.status_code, resp.json()["active"]) == (200, False), resp.text
            after = store.get("leaver")
            changed = {"enabled", "disabled_at", "updated_at"}
            changed |= {"session_epoch", "session_generation"}
            assert after.enabled is False
            assert after.model_dump(exclude=changed) == before.model_dump(exclude=changed)
            store.put(before)
        changes = [e["details"] for e in audit_events if e["event"] == "auth.account.updated"]
        assert changes == [{"via": "scim", "fields": ["enabled"], "enabled": False}] * 2

    @pytest.mark.parametrize("username", ["admin", "breakglass"])
    def test_a_rejected_body_never_disables_a_recovery_account(
        self, app, client, admin_headers, username
    ):
        store = app.state.account_store
        if store.get(username) is None:
            store.create(username, "p" * 14, allow_protected=True)
        body = {"schemas": [USER_SCHEMA], "active": False, "emails": "x"}
        resp = client.put(f"{BASE}/Users/{username}", json=body, headers=admin_headers)
        assert resp.status_code == 403, resp.text
        assert store.get(username).enabled is True

    @pytest.mark.parametrize("form", ["put", "patch-path"])
    @pytest.mark.parametrize("file", ["aaa.yaml", "zzz.yaml"])
    @pytest.mark.parametrize("content", ["{not: [yaml", "enabled: maybe\n", "- a list\n"])
    def test_an_admin_is_disabled_beside_an_account_file_that_does_not_load(
        self, app, client, admin_headers, form, file, content
    ):
        store = app.state.account_store
        store.create("leaver", "p" * 14)
        app.state.group_store.add_member("dfe-admins", "leaver")
        (store._dir / file).write_text(content)

        client.request(
            "PUT" if form == "put" else "PATCH",
            f"{BASE}/Users/leaver",
            json={"schemas": [USER_SCHEMA], "userName": "leaver", "active": False}
            if form == "put"
            else {"schemas": [PATCH_SCHEMA], "Operations": [_OFF]},
            headers=admin_headers,
        )

        assert store.get("leaver").enabled is False

    @pytest.mark.parametrize("form", ["create", "put", "patch-value"])
    @pytest.mark.parametrize(
        ("pair", "accepted"),
        [
            pytest.param('"active": false, "active": true', False, id="repeated-key"),
            pytest.param('"active": false, "Active": "True"', False, id="two-spellings"),
            pytest.param('"active": false, "Active": "False"', True, id="agreeing"),
        ],
    )
    def test_active_given_twice_must_agree(self, app, client, admin_headers, form, pair, accepted):
        user = f'"schemas": ["{USER_SCHEMA}"], "userName": "leaver"'
        headers = {**admin_headers, "Content-Type": "application/scim+json"}
        if form == "create":
            resp = client.post(f"{BASE}/Users", content=f"{{{user}, {pair}}}", headers=headers)
        else:
            client.post(f"{BASE}/Users", content=f"{{{user}}}", headers=headers)
            put = form == "put"
            operations = f'[{{"op": "replace", "value": {{{pair}}}}}]'
            resp = client.request(
                "PUT" if put else "PATCH",
                f"{BASE}/Users/leaver",
                content=f"{{{user}, {pair}}}"
                if put
                else f'{{"schemas": ["{PATCH_SCHEMA}"], "Operations": {operations}}}',
                headers=headers,
            )

        account = app.state.account_store.get("leaver")
        if accepted:
            assert resp.is_success, resp.text
            assert account.enabled is False
        else:
            assert (resp.status_code, resp.json()["scimType"]) == (400, "invalidValue")
            assert account is None or account.enabled

    @pytest.mark.parametrize("form", ["put", "patch-path", "patch-value"])
    @pytest.mark.parametrize("value", [False, "False"])
    def test_a_disable_ends_live_sessions(self, app, client, admin_headers, form, value):
        store = app.state.account_store
        store.create("leaver", "")
        store.update("leaver", source_provider="scim")
        token = session_token(app, app.state.settings, {"sub": "leaver"})
        live = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/auth/me", headers=live).status_code == 200

        _send_active(client, admin_headers, form=form, value=value)

        assert client.get("/api/v1/auth/me", headers=live).status_code == 401
        store.update("leaver", enabled=True)
        assert client.get("/api/v1/auth/me", headers=live).status_code == 401

    def test_put_replaces_attributes(self, app, client, admin_headers):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "put-user", "active": True},
            headers=admin_headers,
        )
        resp = client.put(
            f"{BASE}/Users/put-user",
            json={
                "schemas": [USER_SCHEMA],
                "userName": "put-user",
                "active": False,
                "externalId": "new-ext",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200
        account = app.state.account_store.get("put-user")
        assert account.enabled is False
        assert account.external_id == "new-ext"

    def test_delete_user(self, app, client, admin_headers):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "gone"},
            headers=admin_headers,
        )
        resp = client.delete(f"{BASE}/Users/gone", headers=admin_headers)
        assert resp.status_code == 204
        assert app.state.account_store.get("gone") is None

    def test_create_requires_write_scope(self, client, viewer_headers):
        resp = client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "blocked"},
            headers=viewer_headers,
        )
        assert resp.status_code == 403


# -- A refused body never echoes what it carried --------------


def _echoes(secret: str, text: str, window: int = 8) -> bool:
    """Whether any run of *window* characters of *secret* appears in *text*.

    pydantic truncates a long input in its error string, so a partial echo counts.
    """
    return any(secret[i : i + window] in text for i in range(len(secret) - window + 1))


# Bodies scim2_models refuses, each carrying a password.
_REFUSED_USER_BODIES = {
    "no_username": lambda pw: {"schemas": [USER_SCHEMA], "password": pw},
    "password_list": lambda pw: {
        "schemas": [USER_SCHEMA],
        "userName": "leak-list",
        "password": [pw],
    },
    "body_list": lambda pw: [{"schemas": [USER_SCHEMA], "userName": "leak-body", "password": pw}],
    "wrong_urn": lambda pw: {
        "schemas": ["urn:example:wrong"],
        "userName": "leak-urn",
        "password": pw,
    },
    "password_object": lambda pw: {
        "schemas": [USER_SCHEMA],
        "userName": "leak-object",
        "password": {"value": pw},
    },
}


class TestScimRefusalsCarryNoPassword:
    @pytest.mark.parametrize("shape", sorted(_REFUSED_USER_BODIES))
    def test_create(self, client, admin_headers, shape):
        password = secrets.token_urlsafe(24)
        resp = client.post(
            f"{BASE}/Users", json=_REFUSED_USER_BODIES[shape](password), headers=admin_headers
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert resp.json()["detail"].startswith("Invalid User")
        assert not _echoes(password, resp.text)
        assert "model_fields" not in resp.text

    def test_put(self, client, admin_headers):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "leak-put"},
            headers=admin_headers,
        )
        password = secrets.token_urlsafe(24)
        resp = client.put(
            f"{BASE}/Users/leak-put",
            json=_REFUSED_USER_BODIES["no_username"](password),
            headers=admin_headers,
        )
        assert resp.status_code == 400, resp.text
        assert not _echoes(password, resp.text)

    def test_patch(self, client, admin_headers):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": "leak-patch"},
            headers=admin_headers,
        )
        password = secrets.token_urlsafe(24)
        resp = client.patch(
            f"{BASE}/Users/leak-patch",
            json={
                "schemas": ["urn:example:wrong"],
                "Operations": [{"op": "replace", "path": "password", "value": password}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 400, resp.text
        assert not _echoes(password, resp.text)

    def test_group_create(self, client, admin_headers):
        secret = secrets.token_urlsafe(24)
        resp = client.post(
            f"{BASE}/Groups",
            json={"schemas": ["urn:example:wrong"], "displayName": "leak-group", "x": secret},
            headers=admin_headers,
        )
        assert resp.status_code == 400, resp.text
        assert not _echoes(secret, resp.text)


# -- Group CRUD via the API -----------------------------------


class TestScimGroups:
    def _make_user(self, client, admin_headers, name):
        client.post(
            f"{BASE}/Users",
            json={"schemas": [USER_SCHEMA], "userName": name},
            headers=admin_headers,
        )

    def test_create_group_lands_in_store(self, app, client, admin_headers):
        self._make_user(client, admin_headers, "gm-1")
        resp = client.post(
            f"{BASE}/Groups",
            json={
                "schemas": [GROUP_SCHEMA],
                "displayName": "scim-team",
                "externalId": "grp-1",
                "members": [{"value": "gm-1"}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["displayName"] == "scim-team"
        assert body["externalId"] == "grp-1"
        assert [m["value"] for m in body["members"]] == ["gm-1"]

        group = app.state.group_store.get("scim-team")
        assert group is not None
        assert group.members == ["gm-1"]
        assert group.source_id == "grp-1"
        assert group.source_provider == "scim"
        # gm-1 is IdP-owned, so its own list stays its assertion. /Users reads membership off the group.
        assert app.state.account_store.get("gm-1").groups == []
        user = client.get(f"{BASE}/Users/gm-1", headers=admin_headers).json()
        assert [membership["value"] for membership in user["groups"]] == ["scim-team"]

    @pytest.mark.parametrize("name", ["../evil", "with space", "a" * 129, "trailing\n"])
    def test_a_displayname_no_group_can_have_is_a_400(self, app, client, admin_headers, name):
        before = sorted(g.name for g in app.state.group_store.list())

        resp = client.post(
            f"{BASE}/Groups",
            json={"schemas": [GROUP_SCHEMA], "displayName": name},
            headers=admin_headers,
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert resp.json()["detail"].startswith("displayName: name ")
        assert sorted(g.name for g in app.state.group_store.list()) == before

    @pytest.mark.parametrize("text", _UNSTORABLE, ids=ascii)
    @pytest.mark.parametrize("field", ["externalId", "members"])
    @pytest.mark.parametrize(
        "route", ["POST /Groups", "PUT /Groups/dfe-viewers", "PATCH /Groups/dfe-viewers"]
    )
    def test_text_the_store_cannot_keep_is_an_invalid_value(
        self, app, client, admin_headers, route, field, text
    ):
        method, path = route.split()
        value = [{"value": text}] if field == "members" else text
        body = {"schemas": [GROUP_SCHEMA], "displayName": "new", field: value}
        if method == "PATCH":
            operation = {"op": "add", "path": "members", "value": [{"value": text}]}
            body = {"schemas": [PATCH_SCHEMA], "Operations": [operation]}
        before = app.state.group_store.list()

        resp = _send(client, admin_headers, method, path, body)

        assert resp.status_code == 400, resp.text
        assert resp.json()["scimType"] == "invalidValue"
        assert app.state.group_store.list() == before

    def test_create_duplicate_group_returns_409(self, client, admin_headers):
        payload = {"schemas": [GROUP_SCHEMA], "displayName": "dup-group"}
        client.post(f"{BASE}/Groups", json=payload, headers=admin_headers)

        resp = client.post(f"{BASE}/Groups", json=payload, headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert resp.json()["scimType"] == "uniqueness"

    def test_create_over_a_group_file_that_does_not_load_returns_409(
        self, app, client, admin_headers
    ):
        """get() reports the file absent, so create() is what keeps it from being replaced."""
        stored = app.state.group_store._dir / "climber.yaml"
        stored.write_text("roles: [admin]\nscope: org:../elsewhere/outside\n", encoding="utf-8")

        resp = client.post(
            f"{BASE}/Groups",
            json={"schemas": [GROUP_SCHEMA], "displayName": "climber"},
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["scimType"] == "uniqueness"
        assert "org:../elsewhere/outside" in stored.read_text(encoding="utf-8")

    def test_get_group(self, client, admin_headers):
        client.post(
            f"{BASE}/Groups",
            json={"schemas": [GROUP_SCHEMA], "displayName": "listable"},
            headers=admin_headers,
        )
        got = client.get(
            f"{BASE}/Groups/listable",
            params={"excludedAttributes": "members"},
            headers=admin_headers,
        )
        assert got.status_code == 200
        assert got.json()["displayName"] == "listable"

    def test_patch_add_and_remove_member(self, app, client, admin_headers):
        self._make_user(client, admin_headers, "pm-1")
        self._make_user(client, admin_headers, "pm-2")
        client.post(
            f"{BASE}/Groups",
            json={"schemas": [GROUP_SCHEMA], "displayName": "patch-grp"},
            headers=admin_headers,
        )
        add = client.patch(
            f"{BASE}/Groups/patch-grp",
            json={
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [
                    {
                        "op": "add",
                        "path": "members",
                        "value": [{"value": "pm-1"}, {"value": "pm-2"}],
                    }
                ],
            },
            headers=admin_headers,
        )
        assert add.status_code == 200, add.text
        assert set(app.state.group_store.get("patch-grp").members) == {"pm-1", "pm-2"}

        remove = client.patch(
            f"{BASE}/Groups/patch-grp",
            json={
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "remove", "path": 'members[value eq "pm-1"]'}],
            },
            headers=admin_headers,
        )
        assert remove.status_code == 200, remove.text
        assert app.state.group_store.get("patch-grp").members == ["pm-2"]

    def test_put_replaces_members(self, app, client, admin_headers):
        self._make_user(client, admin_headers, "rp-1")
        self._make_user(client, admin_headers, "rp-2")
        client.post(
            f"{BASE}/Groups",
            json={
                "schemas": [GROUP_SCHEMA],
                "displayName": "replace-grp",
                "members": [{"value": "rp-1"}],
            },
            headers=admin_headers,
        )
        resp = client.put(
            f"{BASE}/Groups/replace-grp",
            json={
                "schemas": [GROUP_SCHEMA],
                "displayName": "replace-grp",
                "members": [{"value": "rp-2"}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert app.state.group_store.get("replace-grp").members == ["rp-2"]
        # Both are IdP-owned, so neither list is written. /Users reads membership off the group.
        stored = [app.state.account_store.get(name).groups for name in ("rp-1", "rp-2")]
        listed = [
            client.get(f"{BASE}/Users/{name}", headers=admin_headers).json().get("groups")
            for name in ("rp-1", "rp-2")
        ]
        assert (stored, listed) == (
            [[], []],
            [None, [{"display": "replace-grp", "value": "replace-grp"}]],
        )

    def test_delete_group_with_members(self, app, client, admin_headers):
        self._make_user(client, admin_headers, "dg-1")
        client.post(
            f"{BASE}/Groups",
            json={
                "schemas": [GROUP_SCHEMA],
                "displayName": "del-grp",
                "members": [{"value": "dg-1"}],
            },
            headers=admin_headers,
        )
        keys = app.state.api_key_store
        keys.create(name="both", groups=["del-grp", "dfe-admins"])
        resp = client.delete(f"{BASE}/Groups/del-grp", headers=admin_headers)
        assert resp.status_code == 204
        assert {key.name: key.groups for key in keys.list()}["both"] == ["dfe-admins"]
        assert app.state.group_store.get("del-grp") is None
        assert "del-grp" not in app.state.account_store.get("dg-1").groups


# -- List filters (RFC 7644 section 3.4.2.2) ------------------


# kind -> (schema, filter attribute, the other kind's attribute, item field, app.state store,
# the rest of each created resource, the query params sent with every list call)
_LISTS = {
    "Users": (
        USER_SCHEMA,
        "userName",
        "displayName",
        "username",
        "account_store",
        lambda name: {"externalId": f"ext-{name}"},
        [],
    ),
    "Groups": (
        GROUP_SCHEMA,
        "displayName",
        "userName",
        "name",
        "group_store",
        lambda name: {"members": [{"value": f"m-{name}"}]},
        [("excludedAttributes", "members")],
    ),
}
_A, _B, _ALL, _REFUSED = ["flt-a"], ["flt-b"], "all", None
# case -> (filter templates, then for Users and for Groups: the names listed, _ALL or _REFUSED)
_FILTERS = {
    "none": ((), _ALL, _ALL),
    "empty": (("",), _ALL, _ALL),
    "eq": (('{attr} eq "flt-a"',), _A, _A),
    "eq_attr_any_case": (('{ATTR} EQ "flt-b"',), _B, _B),
    "eq_value_any_case": (('{attr} eq "FLT-A"',), _A, _A),
    "eq_no_match": (('{attr} eq "flt-none"',), [], []),
    "external_id": (('externalId eq "ext-flt-a"',), _A, _REFUSED),
    "external_id_case_exact": (('externalId eq "EXT-FLT-A"',), [], _REFUSED),
    "id": (('id eq "flt-a"',), _REFUSED, _A),
    "id_case_exact": (('id eq "FLT-A"',), _REFUSED, []),
    "member_check": (('id eq "flt-a" and members[value eq "m-flt-a"]',), _REFUSED, _A),
    "member_check_reversed": (('members[ VALUE eq "m-flt-a" ] AND id eq "flt-a"',), _REFUSED, _A),
    "member_check_not_member": (('id eq "flt-a" and members[value eq "m-flt-b"]',), _REFUSED, []),
    # U+FB02 case-folds to "fl", U+017F to "s": neither may reach an ASCII name or keyword.
    "eq_value_unicode_fold": (('{attr} eq "' + chr(0xFB02) + 't-a"',), [], []),
    "members_unicode_attr": (
        ('id eq "flt-a" and member' + chr(0x17F) + '[value eq "m-flt-a"]',),
        _REFUSED,
        _REFUSED,
    ),
    "members_scalar": (('members eq "m-flt-a" and id eq "flt-a"',), _REFUSED, _REFUSED),
    "members_alone": (('members[value eq "m-flt-a"]',), _REFUSED, _REFUSED),
    "members_by_name": (('{attr} eq "flt-a" and members[value eq "m-flt-a"]',), _REFUSED, _REFUSED),
    "same_attr_twice": (('id eq "flt-a" and id eq "flt-b"',), _REFUSED, _REFUSED),
    "other_kinds_attr": (('{other} eq "flt-a"',), _REFUSED, _REFUSED),
    "starts_with": (('{attr} sw "flt"',), _REFUSED, _REFUSED),
    "compound": (('{attr} eq "flt-a" and active eq true',), _REFUSED, _REFUSED),
    "or": (('{attr} eq "flt-a" or {attr} eq "flt-b"',), _REFUSED, _REFUSED),
    "unquoted": (("{attr} eq flt-a",), _REFUSED, _REFUSED),
    "garbage": (("((( not a filter",), _REFUSED, _REFUSED),
    "repeated": (("((( not a filter", ""), _REFUSED, _REFUSED),
}


@pytest.mark.parametrize("kind", sorted(_LISTS))
@pytest.mark.parametrize("case", sorted(_FILTERS))
def test_list_filter(app, client, admin_headers, kind, case):
    """A filter the list cannot honour is refused, never answered with every resource."""
    schema, attr, other, key, store, rest, extra = _LISTS[kind]
    for name in ("flt-a", "flt-b"):
        body = {"schemas": [schema], attr: name, **rest(name)}
        client.post(f"{BASE}/{kind}", json=body, headers=admin_headers)
    templates, users_want, groups_want = _FILTERS[case]
    want = users_want if kind == "Users" else groups_want
    fmt = {"attr": attr, "ATTR": attr.upper(), "other": other}
    params = [("filter", template.format(**fmt)) for template in templates] + extra

    resp = client.get(f"{BASE}/{kind}", params=params, headers=admin_headers)

    body = resp.json()
    if want == "all":
        want = [getattr(item, key) for item in getattr(app.state, store).list()]
    expected = (400, "invalidFilter") if want is None else (200, LIST_SCHEMA, sorted(want))
    listed = (200, body["schemas"][0], sorted(r[attr] for r in body.get("Resources") or []))
    got = listed if resp.status_code == 200 else (resp.status_code, body.get("scimType"))
    assert got == expected
    assert resp.headers["content-type"].startswith("application/scim+json")


@pytest.mark.parametrize("kind", sorted(_LISTS))
def test_a_request_with_no_token_is_401(client, kind):
    assert client.get(f"{BASE}/{kind}", params={"filter": "garbage"}).status_code == 401


# -- The protected-name floor (issue #505) --------------------


@pytest.mark.parametrize("username", ["admin", BREAKGLASS])
class TestScimProtectedNames:
    """An IdP holding account:write may not remove either account's way back in."""

    def test_patch_active_false_is_refused(
        self, recovery_accounts, client, admin_headers, username
    ):
        resp = client.patch(
            f"{BASE}/Users/{username}",
            json={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "path": "active", "value": False}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert resp.json()["scimType"] == "mutability"
        assert recovery_accounts.state.account_store.get(username).enabled is True

    def test_patch_bare_active_false_is_refused(
        self, recovery_accounts, client, admin_headers, username
    ):
        """The pathless form IdPs also send: {"value": {"active": false}}."""
        resp = client.patch(
            f"{BASE}/Users/{username}",
            json={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "value": {"active": False}}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        assert recovery_accounts.state.account_store.get(username).enabled is True

    def test_put_active_false_is_refused(self, recovery_accounts, client, admin_headers, username):
        resp = client.put(
            f"{BASE}/Users/{username}",
            json={"schemas": [USER_SCHEMA], "userName": username, "active": False},
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        assert recovery_accounts.state.account_store.get(username).enabled is True

    def test_delete_user_is_refused(self, recovery_accounts, client, admin_headers, username):
        resp = client.delete(f"{BASE}/Users/{username}", headers=admin_headers)
        assert resp.status_code == 403, resp.text
        assert recovery_accounts.state.account_store.get(username) is not None

    def test_group_patch_remove_is_refused(
        self, recovery_accounts, client, admin_headers, username
    ):
        resp = client.patch(
            f"{BASE}/Groups/{RECOVERY_GROUP}",
            json={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "remove", "path": f'members[value eq "{username}"]'}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        group = recovery_accounts.state.group_store.get(RECOVERY_GROUP)
        assert username in group.members
        assert RECOVERY_GROUP in recovery_accounts.state.account_store.get(username).groups

    def test_group_put_dropping_it_is_refused(
        self, recovery_accounts, client, admin_headers, username
    ):
        resp = client.put(
            f"{BASE}/Groups/{RECOVERY_GROUP}",
            json={
                "schemas": [GROUP_SCHEMA],
                "displayName": RECOVERY_GROUP,
                "members": [{"value": "nobody"}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        assert username in recovery_accounts.state.group_store.get(RECOVERY_GROUP).members

    def test_group_delete_is_refused(self, recovery_accounts, client, admin_headers, username):
        resp = client.delete(f"{BASE}/Groups/{RECOVERY_GROUP}", headers=admin_headers)
        assert resp.status_code == 403, resp.text
        assert recovery_accounts.state.group_store.get(RECOVERY_GROUP) is not None
        assert username in recovery_accounts.state.group_store.get(RECOVERY_GROUP).members


class TestScimBreakglassDoesNotHoldTheAdminFloor:
    """A usable break-glass account does not let SCIM cut off the last real admin (#347)."""

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            pytest.param("DELETE", "Users/ops", None, id="delete-user"),
            pytest.param(
                "PATCH",
                "Users/ops",
                {
                    "schemas": [PATCH_SCHEMA],
                    "Operations": [{"op": "replace", "path": "active", "value": False}],
                },
                id="deactivate-user",
            ),
            pytest.param(
                "PUT",
                "Groups/ops-admins",
                {"schemas": [GROUP_SCHEMA], "displayName": "ops-admins", "members": []},
                id="empty-group",
            ),
            pytest.param("DELETE", "Groups/ops-admins", None, id="delete-group"),
        ],
    )
    def test_the_last_non_breakglass_admin_is_refused(
        self, recovery_accounts, client, app, method, path, body
    ):
        groups = recovery_accounts.state.group_store
        store = recovery_accounts.state.account_store
        groups.create("ops-admins", ["admin"], members=["ops"])
        store.create("ops", secrets.token_urlsafe(16), groups=["ops-admins"])
        store.update("admin", enabled=False, allow_protected=True)
        assert store.get(BREAKGLASS).enabled is True
        # A break-glass session reaches no SCIM route, so an admin API key makes the write.
        _meta, key = recovery_accounts.state.api_key_store.create("floor", groups=["dfe-admins"])

        resp = client.request(method, f"{BASE}/{path}", json=body, headers={"X-API-Key": key})

        assert resp.status_code == 409, resp.text
        assert "break-glass" in resp.json()["detail"]
        assert store.get("ops").enabled is True
        assert groups.get("ops-admins").members == ["ops"]


class TestScimProtectedNamesStillWork:
    @pytest.mark.parametrize("sent", ["put", "put-emails", "patch"])
    @pytest.mark.parametrize("email", ["admin@dfe.local", "admin@example.com"])
    def test_a_recovery_account_keeps_its_email(
        self, recovery_accounts, client, admin_headers, sent, email
    ):
        store = recovery_accounts.state.account_store
        before = store.update(BREAKGLASS, email=email)
        emails = [{"type": "work", "value": email}]
        body: dict = {"schemas": [USER_SCHEMA], "userName": BREAKGLASS, "active": True}
        if sent == "put-emails":
            body["emails"] = emails
        if sent == "patch":
            operation = {"op": "replace", "path": "emails", "value": emails}
            body = {"schemas": [PATCH_SCHEMA], "Operations": [operation]}

        resp = client.request(
            sent.partition("-")[0].upper(),
            f"{BASE}/Users/{BREAKGLASS}",
            json=body,
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        after = store.get(BREAKGLASS)
        assert (after.email, after.email_verified) == (email, before.email_verified)

    def test_a_protected_account_keeps_its_contact_fields_editable(
        self, recovery_accounts, client, admin_headers
    ):
        resp = client.put(
            f"{BASE}/Users/{BREAKGLASS}",
            json={"schemas": [USER_SCHEMA], "userName": BREAKGLASS, "active": True},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert recovery_accounts.state.account_store.get(BREAKGLASS).enabled is True

    def test_an_unprotected_member_of_the_admin_group_still_comes_out(
        self, recovery_accounts, client, admin_headers
    ):
        recovery_accounts.state.group_store.add_member(RECOVERY_GROUP, "operator")
        resp = client.patch(
            f"{BASE}/Groups/{RECOVERY_GROUP}",
            json={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "remove", "path": 'members[value eq "operator"]'}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert "operator" not in recovery_accounts.state.group_store.get(RECOVERY_GROUP).members

    def test_a_refused_batch_leaves_the_other_members_in_place(
        self, recovery_accounts, client, admin_headers
    ):
        """The remove-with-no-filter form clears the group. Nothing may be detached."""
        recovery_accounts.state.group_store.add_member(RECOVERY_GROUP, "operator")
        resp = client.patch(
            f"{BASE}/Groups/{RECOVERY_GROUP}",
            json={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "remove", "path": "members"}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        members = recovery_accounts.state.group_store.get(RECOVERY_GROUP).members
        assert {"admin", BREAKGLASS, "operator"} <= set(members)


# -- Discovery ------------------------------------------------


class TestScimDiscovery:
    def test_service_provider_config(self, client):
        resp = client.get(f"{BASE}/ServiceProviderConfig")
        assert resp.status_code == 200
        body = resp.json()
        assert body["patch"]["supported"] is True
        assert body["bulk"]["supported"] is False
        assert body["authenticationSchemes"][0]["type"] == "oauthbearertoken"

    def test_resource_types(self, client):
        resp = client.get(f"{BASE}/ResourceTypes")
        assert resp.status_code == 200
        ids = {r["id"] for r in resp.json()["Resources"]}
        assert ids == {"User", "Group"}

    def test_schemas(self, client):
        resp = client.get(f"{BASE}/Schemas")
        assert resp.status_code == 200
        ids = {s["id"] for s in resp.json()["Resources"]}
        assert USER_SCHEMA in ids
        assert GROUP_SCHEMA in ids
