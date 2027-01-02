#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_jit.py
#  Purpose:      Unit tests for JitProvisioner shadow account creation
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import asyncio
import contextlib
import gc
import json
import re
import warnings
from contextlib import contextmanager

import pytest

from dfe_engine.api.deps import account_for_session_subject
from dfe_engine.auth.accounts import AccountStore
from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS_USERNAME
from dfe_engine.auth.groups import GroupStore
from dfe_engine.auth.jit import (
    JitAccountUnavailableError,
    JitIdentityCollisionError,
    JitLinkRequiredError,
    JitNoRoleError,
    JitProvisioner,
    JitSubjectUnusableError,
)
from dfe_engine.auth.membership import groups_held
from dfe_engine.auth.models import AuthenticationError
from dfe_engine.auth.scim_mapping import SCIM_SOURCE_PROVIDER
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.hyperdx.client import HyperDXClient
from tests.support.failing_stores import StampFailingAccountStore
from tests.support.loopback import CountingListener
from tests.support.present import present
from tests.support.racing_stores import LinkingAccountStore, RacingAccountStore
from tests.unit.test_auth.factories import (
    make_jit_provisioner,
    make_link_ticket,
    make_linked_identity,
)
from tests.unit.test_auth.jit_cases import (
    COMPLETE_LINK_STALE_CASES,
    ENSURE_ACCOUNT_LINK_CASES,
    ENSURE_ACCOUNT_LINK_REFUSED_CASES,
    ENTRA_SUBJECT,
    JANE,
    SCIM_IDENTITY_CASES,
    SECOND_SUBJECT_CASES,
    CompleteLinkStaleCase,
    EnsureAccountLinkCase,
    EnsureAccountLinkRefusedCase,
    ScimIdentityCase,
    SecondSubjectCase,
)

NO_LOOP_EVENT = "JIT HyperDX invite skipped - no running event loop"


@pytest.fixture
def stores(tmp_path):
    accounts = AccountStore(tmp_path / "accounts")
    groups = GroupStore(tmp_path / "groups")
    # Each linked, for entra, to the identifier an IdP that sends group names asserts: its name.
    for name, role in (
        ("acme-viewers", "org_viewer"),
        ("dfe-admins", "admin"),
        ("dfe-analysts", "data_analyst"),
    ):
        groups.create(name, roles=[role], source_provider="entra", source_id=name)
    groups.update("acme-viewers", org_ids=["acme"])
    return accounts, groups


def test_an_account_signs_in_while_the_delete_marks_cannot_be_read(stores, monkeypatch):
    accounts, groups = stores
    accounts.create("jane", "")
    jit = JitProvisioner(account_store=accounts, group_store=groups)

    def refuse(_markers):
        raise SavedObjectsLeftError("deletes whose marks can't be read")

    monkeypatch.setattr(accounts.deletes, "claimed", refuse)

    asyncio.run(jit.finish_earlier_deletes("jane"))
    with pytest.raises(SavedObjectsLeftError):
        asyncio.run(jit.finish_earlier_deletes("new"))


def refusals(events: list[dict]) -> list[tuple[str, str, str]]:
    """The (subject, provider, reason) of each login the provisioner audited as refused."""
    return [
        (e["user_id"], e["source_provider"], e["reason"])
        for e in events
        if e["event"] == "auth.jit.login_refused"
    ]


def created_org_ids(events: list[dict]) -> list[list[str]]:
    """The org ids each account the provisioner audited as created was assigned to."""
    return [e["org_ids"] for e in events if e["event"] == "auth.jit.account_created"]


def external_account(
    store: AccountStore, username: str, provider: str, groups: list[str], *, subject: str = ""
):
    """Seed a shadow account owned by *provider*, as a first JIT login by *subject* leaves it.

    With no *subject* it is an account made before the subject was recorded.
    """
    store.create(username, "", allow_protected=True, groups=groups)
    return store.update(username, external=True, source_provider=provider, subject=subject)


def scim_account(store, username: str, *, external_id: str = "", user_name: str = ""):
    """Seed an account as the SCIM face provisions one (``api/v1/scim.py`` create_user).

    The stamp comes from the mapper the route uses, so the test follows a change
    of stamp rather than pinning a copy of it.
    """
    store.create(username, "provisioned-Pw-1", allow_protected=True, groups=[])
    return store.update(
        username,
        enabled=True,
        external_id=external_id,
        scim_user_name=user_name,
        source_provider=SCIM_SOURCE_PROVIDER,
    )


class TestSanitiseUsername:
    def test_email(self):
        assert JitProvisioner.sanitise_username("jane@corp.com") == "jane-corp-com"

    def test_complex_email(self):
        assert (
            JitProvisioner.sanitise_username("user.name+tag@example.co.uk")
            == "user-name-tag-example-co-uk"
        )

    def test_already_safe(self):
        assert JitProvisioner.sanitise_username("simple-user") == "simple-user"


class TestASubjectThatNamesNoAccount:
    """A stem that is empty or longer than an account name leaves nothing to create."""

    @pytest.mark.parametrize("subject", ["@@@", "a" * 129], ids=["empty-stem", "too-long"])
    def test_it_is_refused_and_nothing_is_written(self, stores, subject):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitSubjectUnusableError) as refused:
            jit.ensure_account(subject, ["dfe-admins"], "entra")

        assert refused.value.reason == "unusable_subject"
        assert str(refused.value) == "OIDC login refused"
        assert accounts.list() == []


class TestEnsureAccount:
    def test_first_login_creates_account(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        account = jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        assert account is not None
        assert account.external is True
        assert account.source_provider == "entra"
        assert account.oidc_id == "entra"
        # Shadow accounts carry an unusable-password sentinel (not a bcrypt hash),
        # so an external identity can never authenticate via local login.
        assert not account.password_hash.startswith("$2")
        assert account.last_login_at != ""

    def test_first_login_stores_oidc_email(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        account = jit.ensure_account("guid-123", ["acme-viewers"], "entra", email="jane@corp.com")
        assert account.email == "jane@corp.com"

    def test_subsequent_login_backfills_oidc_email(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("guid-123", ["acme-viewers"], "entra")
        assert accounts.get("guid-123").email == ""

        jit.ensure_account("guid-123", ["acme-viewers"], "entra", email="jane@corp.com")
        assert accounts.get("guid-123").email == "jane@corp.com"

    def test_first_login_stores_oidc_name(self, stores):
        accounts, groups = stores
        groups.update("acme-viewers", source_provider="okta")
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        account = jit.ensure_account(
            name="Jane Citizen",
            oidc_groups=["acme-viewers"],
            source_provider="okta",
            user_id="00u15mxs3ecygt7oj698",
        )
        assert account.name == "Jane Citizen"

    def test_subsequent_login_backfills_oidc_name(self, stores):
        accounts, groups = stores
        groups.update("acme-viewers", source_provider="okta")
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account(
            oidc_groups=["acme-viewers"], source_provider="okta", user_id="00u15mxs3ecygt7oj698"
        )
        assert accounts.get("00u15mxs3ecygt7oj698").name == ""

        jit.ensure_account(
            name="Jane Citizen",
            oidc_groups=["acme-viewers"],
            source_provider="okta",
            user_id="00u15mxs3ecygt7oj698",
        )
        assert accounts.get("00u15mxs3ecygt7oj698").name == "Jane Citizen"

    def test_login_without_name_keeps_stored_name(self, stores):
        accounts, groups = stores
        groups.update("acme-viewers", source_provider="okta")
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account(
            name="Jane Citizen",
            oidc_groups=["acme-viewers"],
            source_provider="okta",
            user_id="00u15mxs3ecygt7oj698",
        )
        jit.ensure_account(
            oidc_groups=["acme-viewers"], source_provider="okta", user_id="00u15mxs3ecygt7oj698"
        )
        assert accounts.get("00u15mxs3ecygt7oj698").name == "Jane Citizen"

    def test_subsequent_login_updates_timestamp(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        first = accounts.get("jane-corp-com")
        jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        second = accounts.get("jane-corp-com")
        assert second.last_login_at >= first.last_login_at
        assert second.oidc_id == "entra"

    def test_groups_updated_on_change(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        jit.ensure_account("jane@corp.com", ["acme-viewers", "dfe-admins"], "entra")
        account = accounts.get("jane-corp-com")
        assert "dfe-admins" in account.groups

    def test_race_condition_handled(self, tmp_path, stores):
        _, groups = stores
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to="race-user-com")
        external_account(
            accounts, "race-user-com", "entra", ["acme-viewers"], subject="race@user.com"
        )
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        # The lookup misses, the create loses the race, the ValueError branch runs.
        account = jit.ensure_account("race@user.com", ["acme-viewers", "dfe-admins"], "entra")

        assert account is not None
        assert account.groups == ["acme-viewers", "dfe-admins"]

    def test_disabled_account_is_refused_and_left_untouched(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        accounts.update("jane-corp-com", enabled=False)
        before = accounts.get("jane-corp-com")

        with pytest.raises(JitAccountUnavailableError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refused.value.reason == "account_disabled"
        stored = accounts.get("jane-corp-com")
        assert stored.enabled is False
        assert stored.groups == before.groups
        assert stored.last_login_at == before.last_login_at

    def test_blocked_account_is_refused_and_left_untouched(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        accounts.update("jane-corp-com", blocked=True)
        before = accounts.get("jane-corp-com")

        with pytest.raises(JitAccountUnavailableError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refused.value.reason == "account_blocked"
        stored = accounts.get("jane-corp-com")
        assert stored.blocked is True
        assert stored.groups == before.groups
        assert stored.last_login_at == before.last_login_at


NO_ROLE_MESSAGE = (
    "OIDC login refused: no DFE group with a role is linked to your identity provider "
    "groups. Ask a DFE administrator to link one."
)


def _linked_jane(*, accounts: AccountStore, groups: GroupStore) -> JitProvisioner:
    """Store an okta account for jane, link an entra sign-in to it, and return the provisioner."""
    accounts.create("jane-okta", "", email=JANE)
    accounts.update(
        "jane-okta", email_verified=True, external=True, source_provider="okta", subject="00u1"
    )
    jit = make_jit_provisioner(account_store=accounts, group_store=groups)
    jit.ensure_account(ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True)
    return jit


class TestEnsureAccountLinks:
    def test_a_group_revoked_during_an_unanswered_sign_in_stays_revoked(self, stores, monkeypatch):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        real = jit._holds_a_role

        def revoke_meanwhile(*args, **kwargs):
            held = real(*args, **kwargs)
            accounts.change_identities(
                "jane-okta",
                lambda fresh: [i.model_copy(update={"groups": []}) for i in fresh.identities],
            )
            return held

        monkeypatch.setattr(jit, "_holds_a_role", revoke_meanwhile)
        jit.ensure_account(
            ENTRA_SUBJECT,
            [],
            "entra",
            email=JANE,
            email_verified=True,
            keep_stored_groups=True,
        )

        assert accounts.get("jane-okta").identities[0].groups == []

    @pytest.mark.parametrize(
        "case", ENSURE_ACCOUNT_LINK_CASES, ids=[case["id"] for case in ENSURE_ACCOUNT_LINK_CASES]
    )
    def test_matches_expected(self, stores, case: EnsureAccountLinkCase):
        accounts, groups = stores
        for account in case["stored"]:
            accounts.put(account=account, allow_protected=True)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        returned = jit.ensure_account(
            ENTRA_SUBJECT,
            ["dfe-analysts"],
            "entra",
            email=case["email"],
            email_verified=case["email_verified"],
        )
        record = accounts.get(ENTRA_SUBJECT)
        assert (
            returned.username,
            [identity.key for identity in returned.identities],
            record.linked_to,
        ) == (case["expected_username"], case["expected_identity_keys"], case["expected_linked_to"])

    @pytest.mark.parametrize(
        "case",
        ENSURE_ACCOUNT_LINK_REFUSED_CASES,
        ids=[case["id"] for case in ENSURE_ACCOUNT_LINK_REFUSED_CASES],
    )
    def test_refused(self, stores, case: EnsureAccountLinkRefusedCase):
        accounts, groups = stores
        for account in case["stored"]:
            accounts.put(account=account)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        with pytest.raises(case["expected_error"], match=re.escape(case["expected_message"])):
            jit.ensure_account(
                ENTRA_SUBJECT,
                case["oidc_groups"],
                "entra",
                email=JANE,
                email_verified=case["email_verified"],
            )
        assert accounts.list() == case["stored"]

    @pytest.mark.parametrize(
        "case", SECOND_SUBJECT_CASES, ids=[case["id"] for case in SECOND_SUBJECT_CASES]
    )
    def test_a_second_subject_from_one_provider_never_links(
        self, stores, audit_events, case: SecondSubjectCase
    ):
        """Refused with nothing written, rather than given an account of its own on the address."""
        accounts, groups = stores
        accounts.put(account=case["stored"])
        jit = JitProvisioner(
            accounts, groups, source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"}
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(
                ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
            )

        assert refused.value.reason == "second_subject"
        assert str(refused.value) == "OIDC login refused"
        assert refusals(audit_events) == [(ENTRA_SUBJECT, "entra", "second_subject")]
        advice = [e["account"] for e in audit_events if "unlink the old sign-in" in e["event"]]
        assert advice == ["jane"]
        assert accounts.list() == [case["stored"]]

    def test_a_bound_scim_account_names_its_provider_by_the_binding(self, stores):
        """A subject recorded before ``oidc_id`` existed came through the provider SCIM is bound to."""
        accounts, groups = stores
        scim_account(accounts, "jane")
        accounts.update("jane", email=JANE, email_verified=True, subject="oid-0002")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(
                ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
            )

        assert refused.value.reason == "second_subject"

    @pytest.mark.parametrize("held", ["own", "linked"])
    @pytest.mark.parametrize(
        ("known_as", "signs_in_as"), [("legacy", "entra"), ("entra", "legacy")]
    )
    def test_a_bound_name_is_the_same_provider(self, stores, held, known_as, signs_in_as):
        """A provider renamed through a binding can't bring a second subject under its other name."""
        accounts, groups = stores
        accounts.create("jane", "", email=JANE)
        if held == "own":
            fields = {"oidc_id": known_as, "source_provider": known_as, "subject": "oid-0002"}
        else:
            identity = make_linked_identity(key="oid-0002", provider=known_as, subject="oid-0002")
            fields = {"identities": [identity], "source_provider": "okta", "subject": "00u1"}
        before = accounts.update("jane", email_verified=True, external=True, **fields)
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={"legacy": "entra"},
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(
                ENTRA_SUBJECT, ["dfe-analysts"], signs_in_as, email=JANE, email_verified=True
            )

        assert refused.value.reason == "second_subject"
        assert accounts.list() == [before]

    @pytest.mark.parametrize("other", ["oid-0002", ""], ids=["refused", "admitted"])
    def test_an_unlisted_link_record_goes_only_with_an_admitted_login(self, stores, other):
        """The account stopped listing this sign-in, and may list another subject in its place."""
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        identities = (
            [make_linked_identity(key=other, provider="entra", subject=other)] if other else []
        )
        accounts.update("jane-okta", identities=identities)
        before = accounts.list()

        def sign_in():
            return jit.ensure_account(
                ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
            )

        if other:
            with pytest.raises(JitIdentityCollisionError) as refused:
                sign_in()
            assert refused.value.reason == "second_subject"
            assert accounts.list() == before
        else:
            assert [i.key for i in sign_in().identities] == [ENTRA_SUBJECT]
            assert present(accounts.get(ENTRA_SUBJECT)).linked_to == "jane-okta"

    def test_a_subject_linked_during_this_login_refuses_the_second(self, tmp_path, stores):
        """Another replica links oid-0002 after this login read the account."""
        _, groups = stores
        accounts = LinkingAccountStore(
            tmp_path / "accounts",
            identity=make_linked_identity(key="oid-0002", provider="entra", subject="oid-0002"),
            username="jane-okta",
        )
        accounts.create("jane-okta", "", email=JANE)
        accounts.update(
            "jane-okta", email_verified=True, external=True, source_provider="okta", subject="00u1"
        )
        accounts.armed = True
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(
                ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
            )

        assert refused.value.reason == "second_subject"
        assert [i.key for i in present(accounts.get("jane-okta")).identities] == ["oid-0002"]
        assert accounts.get(ENTRA_SUBJECT) is None

    def test_a_linked_session_binds_the_account(self, stores):
        accounts, groups = stores
        _linked_jane(accounts=accounts, groups=groups)
        assert account_for_session_subject(accounts, ENTRA_SUBJECT).username == "jane-okta"

    def test_a_later_login_records_its_groups_on_its_entry(self, stores):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        returned = jit.ensure_account(
            ENTRA_SUBJECT, ["dfe-admins", "dfe-analysts"], "entra", email=JANE
        )
        assert (returned.username, returned.identities[0].groups, returned.groups) == (
            "jane-okta",
            ["dfe-admins", "dfe-analysts"],
            [],
        )

    def test_a_later_login_holding_no_role_ends_every_session(self, stores):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        before = accounts.get("jane-okta").session_generation
        with pytest.raises(JitNoRoleError, match=re.escape(NO_ROLE_MESSAGE)):
            jit.ensure_account(ENTRA_SUBJECT, ["unlinked-team"], "entra", email=JANE)
        assert accounts.get("jane-okta").session_generation == before + 1

    def test_a_disabled_account_refuses_its_linked_sign_ins(self, stores):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        accounts.update("jane-okta", enabled=False)
        with pytest.raises(JitAccountUnavailableError, match="Account disabled"):
            jit.ensure_account(ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE)

    def test_another_providers_login_cannot_use_a_link_record(self, stores):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        with pytest.raises(JitIdentityCollisionError, match="OIDC login refused"):
            jit.ensure_account(ENTRA_SUBJECT, ["dfe-analysts"], "google", email=JANE)

    def test_a_proxied_email_change_drops_the_proof(self, stores):
        accounts, groups = stores
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        jit.ensure_account(
            ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
        )
        returned = jit.ensure_account(
            ENTRA_SUBJECT, ["dfe-analysts"], "entra", email="evil@corp.com"
        )
        assert (returned.email, returned.email_verified) == ("evil@corp.com", False)

    def test_a_link_record_nothing_lists_starts_again(self, stores):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        accounts.delete("jane-okta")
        returned = jit.ensure_account(ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE)
        assert (returned.username, returned.linked_to, returned.source_provider) == (
            ENTRA_SUBJECT,
            "",
            "entra",
        )


class TestCompleteLink:
    def test_links_the_local_account(self, stores):
        accounts, groups = stores
        accounts.create("kaz", "", email=JANE)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        ticket = make_link_ticket(
            account="kaz",
            email=JANE,
            groups=["dfe-analysts"],
            provider="entra",
            subject=ENTRA_SUBJECT,
        )
        returned = jit.complete_link(ticket=ticket)
        bound = account_for_session_subject(accounts, ENTRA_SUBJECT)
        assert (returned.username, [i.key for i in returned.identities], bound.username) == (
            "kaz",
            [ENTRA_SUBJECT],
            "kaz",
        )

    def test_a_password_does_not_link_a_second_subject(self, stores):
        accounts, groups = stores
        accounts.create("kaz", "", email=JANE)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        for subject in ("oid-0002", ENTRA_SUBJECT):
            ticket = make_link_ticket(
                account="kaz",
                email=JANE,
                groups=["dfe-analysts"],
                provider="entra",
                subject=subject,
            )
            if subject == "oid-0002":
                jit.complete_link(ticket=ticket)
        before = accounts.list()

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.complete_link(ticket=ticket)

        assert refused.value.reason == "second_subject"
        assert accounts.list() == before

    def test_an_unlisted_link_record_does_not_block_the_password(self, stores):
        """The callback leaves the record alone, so redeeming its ticket replaces it."""
        accounts, groups = stores
        accounts.create("kaz", "", email=JANE)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        ticket = make_link_ticket(
            account="kaz",
            email=JANE,
            groups=["dfe-analysts"],
            provider="entra",
            subject=ENTRA_SUBJECT,
        )
        jit.complete_link(ticket=ticket)
        accounts.update("kaz", identities=[])
        with pytest.raises(JitLinkRequiredError):
            jit.ensure_account(
                ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
            )

        returned = jit.complete_link(ticket=ticket)

        assert (returned.username, [i.key for i in returned.identities]) == ("kaz", [ENTRA_SUBJECT])

    def test_a_repeated_redemption_keeps_one_link(self, stores):
        accounts, groups = stores
        accounts.create("kaz", "", email=JANE)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        ticket = make_link_ticket(
            account="kaz",
            email=JANE,
            groups=["dfe-analysts"],
            provider="entra",
            subject=ENTRA_SUBJECT,
        )
        jit.complete_link(ticket=ticket)
        returned = jit.complete_link(ticket=ticket)
        assert (returned.username, [i.key for i in returned.identities]) == ("kaz", [ENTRA_SUBJECT])

    @pytest.mark.parametrize(
        "case", COMPLETE_LINK_STALE_CASES, ids=[case["id"] for case in COMPLETE_LINK_STALE_CASES]
    )
    def test_stale(self, stores, case: CompleteLinkStaleCase):
        accounts, groups = stores
        for account in case["stored"]:
            accounts.put(account=account)
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        ticket = make_link_ticket(
            account="kaz",
            email=JANE,
            groups=["dfe-analysts"],
            provider="entra",
            subject=ENTRA_SUBJECT,
        )
        with pytest.raises(JitIdentityCollisionError, match="OIDC login refused") as refused:
            jit.complete_link(ticket=ticket)
        assert (refused.value.reason, accounts.list()) == ("link_stale", case["stored"])


class TestALoginThatWouldHoldNoRole:
    """The linked DFE groups are the allowlist: an IdP user in none of them gets no account."""

    @pytest.mark.parametrize(
        "asserted", [["unlinked-group"], []], ids=["groups-link-nothing", "no-groups-claim"]
    )
    def test_a_first_login_is_refused_and_leaves_no_account(self, stores, audit_events, asserted):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError) as refused:
            jit.ensure_account("jane@corp.com", asserted, "entra", email="jane@corp.com")

        assert (refused.value.reason, refused.value.source_provider) == ("no_role_granted", "entra")
        assert accounts.list() == []
        assert refusals(audit_events) == [("jane@corp.com", "entra", "no_role_granted")]
        assert created_org_ids(audit_events) == []

    def test_a_group_linked_to_another_provider_admits_nothing(self, stores):
        accounts, groups = stores
        groups.update("dfe-admins", source_provider="okta")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError):
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert accounts.list() == []
        assert jit.ensure_account("jane@corp.com", ["dfe-admins"], "okta").source_provider == "okta"

    def test_a_linked_group_that_carries_no_role_admits_nothing(self, stores):
        """The group sync links every directory group with no role, so a link alone is no grant."""
        accounts, groups = stores
        groups.create("everyone", roles=[], source_provider="entra", source_id="g-everyone")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError):
            jit.ensure_account("jane@corp.com", ["g-everyone"], "entra")

        assert accounts.list() == []

    def test_the_message_says_what_fixes_it_and_names_no_group(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError) as refused:
            jit.ensure_account("jane@corp.com", ["secret-team"], "entra")

        message = str(refused.value)
        assert message == NO_ROLE_MESSAGE
        assert not [name for name in ("secret-team", "dfe-admins", "jane") if name in message]

    def test_an_existing_account_now_in_no_linked_group_is_refused_and_loses_its_roles(
        self, stores, audit_events
    ):
        """A token issued before the refusal resolves its roles from the account, so it loses them."""
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")
        before = accounts.get("jane-corp-com")
        assert groups_held(before, groups.list(), bindings={}) == ["dfe-admins"]

        with pytest.raises(JitNoRoleError):
            jit.ensure_account("jane@corp.com", ["unlinked-group"], "entra", email="new@corp.com")

        stored = accounts.get("jane-corp-com")
        assert stored.groups == ["unlinked-group"]
        assert groups_held(stored, groups.list(), bindings={}) == []
        assert (stored.last_login_at, stored.email) == (before.last_login_at, before.email)
        assert stored.session_marker() != before.session_marker()
        assert refusals(audit_events) == [("jane@corp.com", "entra", "no_role_granted")]
        ended = [e for e in audit_events if e["event"] == "auth.account.sessions_ended"]
        assert [(e["target_user"], e["details"]) for e in ended] == [
            ("jane-corp-com", {"reason": "no_role_granted"})
        ]

    def test_an_operator_membership_with_a_role_keeps_an_existing_account_in(self, stores):
        """No role is granted to an account directly. A membership an operator adds is the nearest."""
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")
        groups.create("ops", roles=["data_viewer"], members=["jane-corp-com"])

        account = jit.ensure_account("jane@corp.com", [], "entra")

        assert account.groups == []
        assert groups_held(account, groups.list(), bindings={}) == ["ops"]

    def test_a_membership_set_before_the_first_login_admits_it(self, stores):
        """A manual-mode provider asserts no groups, so its users get in only this way."""
        accounts, groups = stores
        groups.create("ops", roles=["data_viewer"], members=["jane-corp-com"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        account = jit.ensure_account("jane@corp.com", [], "corp-manual")

        assert (account.username, account.source_provider) == ("jane-corp-com", "corp-manual")

    def test_a_membership_in_a_group_with_no_role_admits_nothing(self, stores):
        accounts, groups = stores
        groups.create("lobby", roles=[], members=["jane-corp-com"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError):
            jit.ensure_account("jane@corp.com", [], "entra")

        assert accounts.list() == []

    def test_a_collision_is_still_refused_as_a_collision(self, stores, audit_events):
        """The identity guards run first, so their reason is never masked by this one."""
        accounts, groups = stores
        accounts.create("jane-corp-com", "localpass", groups=[])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account("jane@corp.com", [], "entra")

        assert refusals(audit_events) == [("jane@corp.com", "entra", "local_account")]


class TestADirectoryThatGaveNoAnswer:
    """Unknown groups are not empty ones, so the account keeps what it last held."""

    def test_an_existing_account_keeps_its_stored_groups_and_its_sessions(
        self, stores, audit_events
    ):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")
        before = accounts.get("jane-corp-com")

        account = jit.ensure_account("jane@corp.com", [], "entra", keep_stored_groups=True)

        assert account.groups == ["dfe-admins"]
        assert groups_held(account, groups.list(), bindings={}) == ["dfe-admins"]
        assert account.session_marker() == before.session_marker()
        assert refusals(audit_events) == []
        assert [e for e in audit_events if e["event"] == "auth.jit.groups_updated"] == []

    def test_stored_groups_with_no_role_are_refused_but_neither_rewritten_nor_logged_out(
        self, stores, audit_events
    ):
        accounts, groups = stores
        external_account(
            accounts, "jane-corp-com", "entra", ["unlinked-group"], subject="jane@corp.com"
        )
        before = accounts.get("jane-corp-com")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError):
            jit.ensure_account("jane@corp.com", [], "entra", keep_stored_groups=True)

        stored = accounts.get("jane-corp-com")
        assert stored.groups == ["unlinked-group"]
        assert stored.session_marker() == before.session_marker()
        assert [e for e in audit_events if e["event"] == "auth.account.sessions_ended"] == []

    def test_a_first_login_has_no_stored_groups_to_keep(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitNoRoleError):
            jit.ensure_account("jane@corp.com", [], "entra", keep_stored_groups=True)

        assert accounts.list() == []


class TestCrossIdentityRefusal:
    """An IdP must not reach an account its own identity does not own (#419).

    The account key is a sanitised subject with no provider in it, so a provider
    asserting ``sub: admin`` once landed on the local admin and replaced its
    group list -- privilege assignment by a third party.
    """

    def test_a_local_account_is_refused_and_left_untouched(self, stores):
        accounts, groups = stores
        accounts.create("jane-corp-com", "localpass", groups=["acme-viewers"], email="j@dfe.local")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra", email="evil@example.com")

        assert refused.value.reason == "local_account"
        stored = accounts.get("jane-corp-com")
        assert stored.groups == ["acme-viewers"]
        assert stored.email == "j@dfe.local"
        assert stored.last_login_at == ""
        assert stored.external is False

    @pytest.mark.parametrize("username", ["jane.doe", "Jane_Doe"])
    def test_a_subject_that_is_a_local_accounts_raw_name_is_refused(self, stores, username):
        """The session binds to the account under the raw subject before the sanitised one."""
        accounts, groups = stores
        accounts.create(username, "localpass", groups=["acme-viewers"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(username, ["dfe-admins"], "entra")

        assert refused.value.reason == "local_account"
        assert accounts.get(jit.sanitise_username(username)) is None
        assert accounts.get(username).groups == ["acme-viewers"]

    @pytest.mark.parametrize("subject", ["apikey:ci", "apikey:"])
    def test_a_subject_in_the_api_key_namespace_is_refused(self, stores, audit_events, subject):
        """A session subject there takes an API key's groups, so an IdP must never mint one."""
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(subject, ["dfe-admins"], "entra")

        assert refused.value.reason == "api_key_subject"
        assert accounts.list() == []
        assert refusals(audit_events) == [(subject, "entra", "api_key_subject")]

    def test_a_subject_that_is_the_providers_own_raw_name_reconciles_that_account(self, stores):
        """The session binds the raw-named account, so a stem-named shadow would be a second."""
        accounts, groups = stores
        external_account(accounts, "jane.doe", "entra", ["acme-viewers"], subject="jane.doe")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        account = jit.ensure_account("jane.doe", ["dfe-analysts"], "entra")

        assert account.username == "jane.doe"
        assert account.groups == ["dfe-analysts"]
        assert accounts.get("jane-doe") is None

    def test_the_race_branch_refuses_a_local_account(self, tmp_path, stores):
        _, groups = stores
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to="jane-corp-com")
        accounts.create("jane-corp-com", "localpass", groups=["acme-viewers"], email="j@dfe.local")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra", email="evil@example.com")

        assert refused.value.reason == "local_account"
        stored = present(AccountStore(tmp_path / "accounts").get("jane-corp-com"))
        assert stored.groups == ["acme-viewers"]
        assert stored.email == "j@dfe.local"

    def test_another_providers_account_is_refused(self, stores):
        accounts, groups = stores
        external_account(accounts, "jane-corp-com", "okta", ["acme-viewers"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refused.value.reason == "provider_mismatch"
        assert accounts.get("jane-corp-com").groups == ["acme-viewers"]

    def test_the_race_branch_refuses_another_provider(self, tmp_path, stores):
        _, groups = stores
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to="jane-corp-com")
        external_account(accounts, "jane-corp-com", "okta", ["acme-viewers"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refused.value.reason == "provider_mismatch"
        assert present(AccountStore(tmp_path / "accounts").get("jane-corp-com")).groups == [
            "acme-viewers"
        ]

    def test_the_owning_provider_still_updates(self, stores):
        """The negative control: an ordinary shadow account still reconciles."""
        accounts, groups = stores
        external_account(
            accounts, "jane-corp-com", "entra", ["acme-viewers"], subject="jane@corp.com"
        )
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        account = jit.ensure_account(
            "jane@corp.com", ["acme-viewers", "dfe-admins"], "entra", email="jane@corp.com"
        )

        assert account.groups == ["acme-viewers", "dfe-admins"]
        assert account.email == "jane@corp.com"
        assert account.last_login_at != ""

    def test_the_message_names_no_account(self, stores):
        """The client is told it was refused, never which local names are taken."""
        accounts, groups = stores
        accounts.create("jane-corp-com", "localpass", groups=["acme-viewers"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        message = str(refused.value)
        assert message == "OIDC login refused"
        assert "jane" not in message
        assert refused.value.reason not in message

    def test_the_refusal_is_audited(self, stores, audit_events):
        """A silent refusal is a security event nobody sees."""
        accounts, groups = stores
        accounts.create("jane-corp-com", "localpass", groups=["acme-viewers"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refusals(audit_events) == [("jane@corp.com", "entra", "local_account")]


class TestOneStemTwoSubjects:
    """sanitise_username folds case and punctuation, so two people can share a stem."""

    FIRST = "Alice.Smith@corp"
    SECOND = "alice-smith@corp"
    STEM = "alice-smith-corp"

    def test_a_second_subject_on_the_stem_is_refused(self, stores, audit_events):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account(self.FIRST, ["acme-viewers"], "entra", email="alice.smith@corp")

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(self.SECOND, ["dfe-admins"], "entra", email="alice-smith@corp")

        assert refused.value.reason == "subject_mismatch"
        assert refusals(audit_events) == [(self.SECOND, "entra", "subject_mismatch")]
        stored = accounts.get(self.STEM)
        assert stored.groups == ["acme-viewers"]
        assert stored.email == "alice.smith@corp"

    def test_the_first_subject_signs_in_again(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        jit.ensure_account(self.FIRST, ["acme-viewers"], "entra")

        account = jit.ensure_account(self.FIRST, ["dfe-analysts"], "entra")

        assert account.groups == ["dfe-analysts"]
        assert account.subject == self.FIRST

    @pytest.mark.parametrize("subject", [FIRST, SECOND, STEM])
    def test_an_account_with_no_subject_is_not_matched_by_its_stem(
        self, stores, audit_events, subject
    ):
        """An account made before the subject was recorded is named by a stem subjects share."""
        accounts, groups = stores
        before = external_account(accounts, self.STEM, "entra", ["acme-viewers"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(subject, ["dfe-admins"], "entra")

        assert refused.value.reason == "subject_unconfirmed"
        assert refusals(audit_events) == [(subject, "entra", "subject_unconfirmed")]
        assert accounts.get(self.STEM) == before

    def test_an_external_id_confirms_an_account_with_no_subject(self, stores):
        accounts, groups = stores
        external_account(accounts, self.STEM, "entra", ["acme-viewers"])
        accounts.update(self.STEM, external_id=self.FIRST)
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account(self.SECOND, ["dfe-admins"], "entra")

        assert jit.ensure_account(self.FIRST, ["acme-viewers"], "entra").subject == self.FIRST

    def test_the_race_branch_refuses_a_second_subject(self, tmp_path, stores):
        _, groups = stores
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to=self.STEM)
        external_account(accounts, self.STEM, "entra", ["acme-viewers"])
        accounts.update(self.STEM, subject=self.FIRST)
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(self.SECOND, ["dfe-admins"], "entra")

        assert refused.value.reason == "subject_mismatch"
        assert present(AccountStore(tmp_path / "accounts").get(self.STEM)).groups == [
            "acme-viewers"
        ]

    def test_a_session_for_the_second_subject_binds_no_account(self, stores):
        """A token already minted for the second subject must not read the first one's account."""
        accounts, groups = stores
        JitProvisioner(account_store=accounts, group_store=groups).ensure_account(
            self.FIRST, ["acme-viewers"], "entra"
        )

        assert account_for_session_subject(accounts, self.FIRST).username == self.STEM
        assert account_for_session_subject(accounts, self.SECOND) is None

    def test_a_session_whose_subject_is_the_stem_binds_no_account(self, stores):
        """The stem is itself a subject an IdP can assert, so the raw lookup checks the record."""
        accounts, groups = stores
        JitProvisioner(account_store=accounts, group_store=groups).ensure_account(
            self.FIRST, ["acme-viewers"], "entra"
        )

        assert account_for_session_subject(accounts, self.STEM) is None


class TestSourceProviderBinding:
    """SCIM and OIDC from the same IdP are ONE identity source (#506).

    A SCIM-provisioned user is stamped ``scim`` and carries ``external=False``, so
    the identity guard read their first OIDC login as a collision with a local
    account. ``auth.source_provider_bindings`` is how a deployment declares that
    its SCIM connector and one named OIDC provider are the same IdP.
    """

    @pytest.mark.parametrize(
        ("stamp", "admitted"),
        [("entra", True), (SCIM_SOURCE_PROVIDER, True), ("legacy", False)],
    )
    def test_a_login_is_admitted_exactly_when_its_account_would_hold_a_role(
        self, stores, stamp, admitted
    ):
        """A SCIM account resolves through scim's bindings, not entra's, so legacy grants it nothing."""
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com", external_id="jane@corp.com")
        groups.create("role-group", roles=["admin"], source_provider=stamp, source_id="g-role")
        bindings = {SCIM_SOURCE_PROVIDER: "entra", "legacy": "entra"}
        jit = JitProvisioner(
            account_store=accounts, group_store=groups, source_provider_bindings=bindings
        )

        if admitted:
            account = jit.ensure_account("jane@corp.com", ["g-role"], "entra")
            assert groups_held(account, groups.list(), bindings=bindings) == ["role-group"]
        else:
            with pytest.raises(JitNoRoleError):
                jit.ensure_account("jane@corp.com", ["g-role"], "entra")
            stored = accounts.get("jane-corp-com")
            assert groups_held(stored, groups.list(), bindings=bindings) == []

    def test_an_unbound_scim_account_is_refused(self, stores):
        """Fail closed: no binding, no adoption."""
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refused.value.reason == "provider_mismatch"
        assert accounts.get("jane-corp-com").groups == []

    def test_the_bound_provider_reconciles_the_account(self, stores):
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com", external_id="jane@corp.com")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        account = jit.ensure_account(
            "jane@corp.com", ["acme-viewers", "dfe-admins"], "entra", email="jane@corp.com"
        )

        assert account.groups == ["acme-viewers", "dfe-admins"]
        assert account.email == "jane@corp.com"
        assert account.last_login_at != ""

    def test_a_scim_account_under_the_raw_subject_is_adopted_without_a_shadow(self, stores):
        """The binding adopts the SCIM account the session binds, so nothing is duplicated."""
        accounts, groups = stores
        scim_account(accounts, "jane.doe")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        account = jit.ensure_account("jane.doe", ["dfe-admins"], "entra", email="jane@corp.com")

        assert account.username == "jane.doe"
        assert account.groups == ["dfe-admins"]
        assert account.source_provider == SCIM_SOURCE_PROVIDER
        assert [a.username for a in accounts.list()] == ["jane.doe"]

    def test_adoption_leaves_the_scim_stamp_alone(self, stores):
        """SCIM still owns the record, so removing the binding re-closes the door."""
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com", external_id="jane@corp.com")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        account = jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert account.source_provider == SCIM_SOURCE_PROVIDER
        assert account.oidc_id == "entra"
        assert account.external is False

    @pytest.mark.parametrize("raced", [False, True], ids=["existing", "raced"])
    @pytest.mark.parametrize(
        "case", SCIM_IDENTITY_CASES, ids=[case["id"] for case in SCIM_IDENTITY_CASES]
    )
    def test_a_first_sign_in_matches_the_provisioned_identity_exactly(
        self, tmp_path, stores, audit_events, raced, case: ScimIdentityCase
    ):
        """The first match records the subject, on the race branch as well."""
        _, groups = stores
        username = case["username"]
        directory = tmp_path / "accounts"
        before = scim_account(
            AccountStore(directory),
            username,
            external_id=case["external_id"],
            user_name=case.get("user_name", ""),
        )
        accounts = (
            RacingAccountStore(directory, blind_to=username) if raced else AccountStore(directory)
        )
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        if case["admitted"]:
            account = jit.ensure_account(case["subject"], ["acme-viewers"], "entra")
            assert (account.username, account.subject) == (username, case["subject"])
        else:
            with pytest.raises(JitIdentityCollisionError) as refused:
                jit.ensure_account(case["subject"], ["acme-viewers"], "entra")
            assert str(refused.value) == "OIDC login refused"
            assert refusals(audit_events) == [(case["subject"], "entra", "subject_unconfirmed")]
            assert accounts.get(username) == before

    @pytest.mark.parametrize("vouched", [None, True])
    def test_a_name_that_differs_only_in_case_is_a_plain_refusal(
        self, stores, audit_events, vouched
    ):
        """Whether the sign-in would get an account of its own or link by its email."""
        accounts, groups = stores
        scim_account(accounts, "Kim-Lee")
        before = accounts.update("Kim-Lee", email="kim@corp.com", email_verified=True)
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account(
                "kim-lee", ["dfe-admins"], "entra", email="kim@corp.com", email_verified=vouched
            )

        assert refusals(audit_events) == [("kim-lee", "entra", "name_case_differs")]
        assert accounts.list() == [before]

    def test_two_old_names_bound_to_one_provider_are_one_provider(self, stores, audit_events):
        accounts, groups = stores
        external_account(accounts, "oid-1", "old-a", ["dfe-admins"], subject="oid-1")
        accounts.update("oid-1", email="jane@corp.com", email_verified=True)
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={"old-a": "entra", "old-b": "entra"},
        )

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account(
                "oid-2", ["dfe-admins"], "old-b", email="jane@corp.com", email_verified=True
            )

        assert refusals(audit_events) == [("oid-2", "old-b", "second_subject")]

    def test_a_refusal_tells_the_operator_how_to_confirm_the_account(self, stores, audit_events):
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        advice = [e for e in audit_events if "externalId" in e["event"]]
        assert [(e["account"], e["user_id"]) for e in advice] == [
            ("jane-corp-com", "jane@corp.com")
        ]

    def test_an_unbound_provider_is_still_refused(self, stores):
        """The binding names ONE provider -- account_write is all it takes to mint a
        SCIM account, so an open rule would let any IdP claim another's users."""
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "okta")

        assert refused.value.reason == "provider_mismatch"
        assert accounts.get("jane-corp-com").groups == []

    def test_the_race_branch_honours_the_binding(self, tmp_path, stores):
        """Both write paths, not just the main one."""
        _, groups = stores
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to="jane-corp-com")
        scim_account(accounts, "jane-corp-com", external_id="jane@corp.com")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        account = jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert account.groups == ["dfe-admins"]

    def test_the_race_branch_refuses_an_unbound_provider(self, tmp_path, stores):
        _, groups = stores
        # Linked for okta, so the login holds a role and reaches the race branch's guard.
        groups.update("dfe-admins", source_provider="okta")
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to="jane-corp-com")
        scim_account(accounts, "jane-corp-com")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "okta")

        assert refused.value.reason == "provider_mismatch"
        assert present(AccountStore(tmp_path / "accounts").get("jane-corp-com")).groups == []

    @pytest.mark.parametrize(
        "bindings",
        [
            {SCIM_SOURCE_PROVIDER: "entra"},
            # The empty stamp is what a local account carries, so an operator who
            # writes it must still not hand any IdP the local credentials.
            {"": "entra"},
            {"oidc": "entra", "": "entra", SCIM_SOURCE_PROVIDER: "entra"},
        ],
    )
    def test_a_local_account_stays_unclaimable(self, stores, bindings):
        """DFE runs standalone on local accounts, so no binding widens the local rule."""
        accounts, groups = stores
        accounts.create("jane-corp-com", "localpass", groups=["acme-viewers"], email="j@dfe.local")
        jit = JitProvisioner(
            account_store=accounts, group_store=groups, source_provider_bindings=bindings
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra", email="evil@example.com")

        assert refused.value.reason == "local_account"
        stored = accounts.get("jane-corp-com")
        assert stored.groups == ["acme-viewers"]
        assert stored.email == "j@dfe.local"
        assert stored.external is False
        assert stored.last_login_at == ""

    def test_the_race_branch_refuses_a_local_account_with_bindings_set(self, tmp_path, stores):
        _, groups = stores
        accounts = RacingAccountStore(tmp_path / "accounts", blind_to="jane-corp-com")
        accounts.create("jane-corp-com", "localpass", groups=["acme-viewers"], email="j@dfe.local")
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={"": "entra", SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refused.value.reason == "local_account"
        assert (
            present(AccountStore(tmp_path / "accounts").get("jane-corp-com")).email == "j@dfe.local"
        )

    def test_a_caller_asserting_no_provider_adopts_nothing(self, stores):
        """A misconfigured proxy_provider must not become a wildcard."""
        accounts, groups = stores
        external_account(accounts, "jane-corp-com", "entra", ["acme-viewers"])
        jit = JitProvisioner(
            account_store=accounts, group_store=groups, source_provider_bindings={"entra": ""}
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "")

        assert refused.value.reason == "provider_mismatch"
        assert accounts.get("jane-corp-com").groups == ["acme-viewers"]

    @pytest.mark.parametrize("protected", ["admin", BREAKGLASS_USERNAME])
    def test_a_binding_cannot_reach_a_recovery_credential(self, stores, protected):
        """The protected floor runs before the identity guard, binding or not."""
        accounts, groups = stores
        scim_account(accounts, protected)
        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            source_provider_bindings={SCIM_SOURCE_PROVIDER: "entra"},
        )

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(protected, ["dfe-admins"], "entra")

        assert refused.value.reason == "protected_account"
        assert accounts.get(protected).groups == []

    def test_the_refusal_is_audited(self, stores, audit_events):
        accounts, groups = stores
        scim_account(accounts, "jane-corp-com")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account("jane@corp.com", ["dfe-admins"], "entra")

        assert refusals(audit_events) == [("jane@corp.com", "entra", "provider_mismatch")]


class TestRecoveryCredentialFloor:
    """The admin and break-glass accounts are how an operator gets in when
    federation is broken or hostile, so no IdP assertion reaches either."""

    @pytest.mark.parametrize("protected", ["admin", BREAKGLASS_USERNAME])
    def test_a_seeded_recovery_account_is_refused(self, stores, protected):
        accounts, groups = stores
        accounts.create(
            protected,
            "localpass",
            allow_protected=True,
            groups=["dfe-admins"],
            email="op@dfe.local",
        )
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(protected, ["acme-viewers"], "entra", email="evil@example.com")

        assert refused.value.reason == "protected_account"
        stored = accounts.get(protected)
        assert stored.groups == ["dfe-admins"]
        assert stored.email == "op@dfe.local"
        assert stored.external is False
        assert stored.last_login_at == ""

    @pytest.mark.parametrize("protected", ["admin", BREAKGLASS_USERNAME])
    def test_a_recovery_name_is_never_created(self, stores, audit_events, protected):
        """Refused before the store is read, so the name cannot be squatted either."""
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError):
            jit.ensure_account(protected, ["dfe-admins"], "entra")

        assert accounts.get(protected) is None
        assert refusals(audit_events) == [(protected, "entra", "protected_account")]

    def test_the_floor_holds_even_when_the_provider_matches(self, stores):
        """Independent of the identity guard: a mis-seeded external admin is still refused."""
        accounts, groups = stores
        external_account(accounts, "admin", "entra", ["dfe-admins"])
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("admin", ["acme-viewers"], "entra")

        assert refused.value.reason == "protected_account"
        assert accounts.get("admin").groups == ["dfe-admins"]

    def test_the_floor_follows_a_renamed_admin(self, stores):
        accounts, groups = stores
        accounts.create("operator", "localpass", groups=["dfe-admins"])
        jit = JitProvisioner(account_store=accounts, group_store=groups, admin_name="operator")

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account("operator", ["acme-viewers"], "entra")

        assert refused.value.reason == "protected_account"
        assert accounts.get("operator").groups == ["dfe-admins"]

    @pytest.mark.parametrize("admin_name", ["ops_admin", "Ops.Admin"])
    def test_the_floor_follows_a_renamed_admin_whose_name_sanitises_away(
        self, stores, audit_events, admin_name
    ):
        """The session looks up the raw name first, so the floor holds the raw form too."""
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups, admin_name=admin_name)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(admin_name, ["dfe-admins"], "entra")

        assert refused.value.reason == "protected_account"
        assert accounts.get(jit.sanitise_username(admin_name)) is None
        assert refusals(audit_events) == [(admin_name, "entra", "protected_account")]

    @pytest.mark.parametrize("subject", ["ADMIN", "_admin_", ".admin.", "admin!"])
    def test_a_subject_that_sanitises_onto_a_recovery_name_is_refused(self, stores, subject):
        """sanitise_username collapses case and punctuation, so the floor compares the key."""
        accounts, groups = stores
        accounts.create("admin", "localpass", groups=["dfe-admins"], allow_protected=True)
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        with pytest.raises(JitIdentityCollisionError) as refused:
            jit.ensure_account(subject, ["acme-viewers"], "entra")

        assert refused.value.reason == "protected_account"
        assert accounts.get("admin").groups == ["dfe-admins"]


class TestEnsureAccountHdxInvite:
    def test_first_login_no_hdx_client_does_not_crash(self, stores):
        """ensure_account with no HyperDX client should succeed without error."""
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups, hyperdx_client=None)
        account = jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        assert account is not None

    def test_first_login_with_disconnected_hdx_client_does_not_crash(self, stores):
        """invite path is fire-and-forget and never breaks account creation."""
        accounts, groups = stores

        class _FakeHdx:
            _connected = False

        jit = JitProvisioner(
            account_store=accounts,
            group_store=groups,
            hyperdx_client=_FakeHdx(),
        )
        # Should not raise even with a fake (disconnected) hdx client
        account = jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
        assert account is not None

    def test_refused_invite_is_logged_and_not_audited(self, stores, audit_events):
        accounts, groups = stores

        class _RefusingHdx:
            async def invite_member(self, user_id):
                return False

        jit = JitProvisioner(
            account_store=accounts, group_store=groups, hyperdx_client=_RefusingHdx()
        )
        asyncio.run(jit._invite_to_hdx("jane@corp.com", "customer-acme"))
        assert not [e for e in audit_events if e["event"] == "auth.jit.hdx_invited"]
        (warned,) = [
            e for e in audit_events if e["event"].startswith("JIT HyperDX invite not sent")
        ]
        assert warned["user_id"] == "jane@corp.com"

    def test_failed_invite_is_logged_by_its_class_and_not_raised(self, stores, audit_events):
        accounts, groups = stores

        class _BrokenHdx:
            async def invite_member(self, user_id):
                raise ConnectionError("hyperdx.internal:8080 refused the invite")

        jit = JitProvisioner(
            account_store=accounts, group_store=groups, hyperdx_client=_BrokenHdx()
        )
        asyncio.run(jit._invite_to_hdx("jane@corp.com", "customer-acme"))
        assert not [e for e in audit_events if e["event"] == "auth.jit.hdx_invited"]
        (warned,) = [e for e in audit_events if e["event"] == "JIT HyperDX invite failed"]
        assert warned["error_type"] == "ConnectionError"
        assert warned["user_id"] == "jane@corp.com"
        assert "hyperdx.internal" not in json.dumps(warned)


class _RecordingHdx:
    """HyperDX client stub recording the invites it was actually awaited for."""

    def __init__(self) -> None:
        self.invited: list[str] = []

    async def invite_member(self, email: str) -> bool:
        self.invited.append(email)
        return True


class TestHdxInviteScheduling:
    """The invite is the org-scoped user's only route to a HyperDX team.

    Scheduling it onto a loop that never runs drops it in silence, so where it
    is scheduled matters as much as that it is (issue #262).
    """

    async def test_invite_runs_under_a_running_loop(self, stores):
        accounts, groups = stores
        hdx = _RecordingHdx()
        jit = JitProvisioner(account_store=accounts, group_store=groups, hyperdx_client=hdx)

        jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")

        assert jit._invite_tasks, "invite was not scheduled onto the running loop"
        await asyncio.gather(*jit._invite_tasks)
        assert hdx.invited == ["jane@corp.com"]

    def test_no_running_loop_logs_and_leaves_no_coroutine(self, stores, audit_events):
        """Off a loop the invite cannot run, so say whose it was."""
        accounts, groups = stores
        hyperdx = CountingListener()
        try:
            client = HyperDXClient(base_url=f"http://127.0.0.1:{hyperdx.port}", api_key="k")
            jit = JitProvisioner(account_store=accounts, group_store=groups, hyperdx_client=client)

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                account = jit.ensure_account("jane@corp.com", ["acme-viewers"], "entra")
                # A coroutine built and dropped warns when it is collected.
                gc.collect()
        finally:
            hyperdx.close()

        assert [str(w.message) for w in caught if "never awaited" in str(w.message)] == []
        assert hyperdx.connections == 0
        assert jit._invite_tasks == set()
        assert account is not None

        (skipped,) = [e for e in audit_events if e["event"] == NO_LOOP_EVENT]
        assert skipped["user_id"] == "jane@corp.com"
        assert skipped["team_name"] == "customer-acme"


class TestResolveHyperdxTeam:
    def test_admin_wins(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        assert jit.resolve_hyperdx_team(["acme-viewers", "dfe-admins"], "entra") == "dfe-admin"

    def test_analyst_wins_over_org(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        team = jit.resolve_hyperdx_team(["acme-viewers", "dfe-analysts"], "entra")
        assert team == "dfe-analysts"

    def test_org_scoped_fallback(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        assert jit.resolve_hyperdx_team(["acme-viewers"], "entra") == "customer-acme"

    def test_no_groups_returns_empty(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        assert jit.resolve_hyperdx_team([], "entra") == ""

    def test_unknown_group_returns_empty(self, stores):
        accounts, groups = stores
        jit = JitProvisioner(account_store=accounts, group_store=groups)
        assert jit.resolve_hyperdx_team(["nonexistent-group"], "entra") == ""

    def test_a_group_the_idp_only_names_gives_no_team(self, stores):
        """A directory user can name a group dfe-admins. Only the id the directory assigns links."""
        _, groups = stores
        groups.create("platform-admins", roles=["admin"])
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        assert jit.resolve_hyperdx_team(["platform-admins"], "entra") == ""

    def test_a_group_linked_to_another_provider_gives_no_team(self, stores):
        _, groups = stores
        groups.update("dfe-admins", source_provider="okta")
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        assert jit.resolve_hyperdx_team(["dfe-admins"], "entra") == ""
        assert jit.resolve_hyperdx_team(["dfe-admins"], "okta") == "dfe-admin"

    def test_an_entra_group_guid_resolves_through_the_source_id(self, stores):
        """Entra sends object GUIDs, so the team has to resolve the same way roles do."""
        _, groups = stores
        groups.update("dfe-admins", source_id="0295f72c-e3f8-4962-9183-f95ef939e3b8")
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        team = jit.resolve_hyperdx_team(["0295f72c-e3f8-4962-9183-f95ef939e3b8"], "entra")
        assert team == "dfe-admin"

    @pytest.mark.parametrize("role", ["admin", "infra_admin", "data_analyst"])
    def test_an_org_scoped_platform_role_gets_the_org_team(self, stores, role):
        """A role bound at one org's scope covers that org alone, never the platform."""
        _, groups = stores
        groups.create(
            "acme-ops",
            roles=[role],
            scope="org:acme",
            source_provider="entra",
            source_id="acme-ops",
        )
        groups.update("acme-ops", org_ids=["acme"])
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        assert jit.resolve_hyperdx_team(["acme-ops"], "entra") == "customer-acme"

    def test_an_org_scoped_admin_does_not_outrank_a_system_analyst(self, stores):
        _, groups = stores
        groups.create(
            "acme-admins",
            roles=["admin"],
            scope="org:acme",
            source_provider="entra",
            source_id="acme-admins",
        )
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        team = jit.resolve_hyperdx_team(["acme-admins", "dfe-analysts"], "entra")
        assert team == "dfe-analysts"

    @pytest.mark.parametrize("role", ["org_viewer", "admin"])
    def test_an_org_scoped_group_without_org_ids_takes_its_owning_org(self, stores, role):
        _, groups = stores
        groups.create(
            "globex-staff",
            roles=[role],
            scope="org:globex",
            source_provider="entra",
            source_id="globex-staff",
        )
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        assert jit.resolve_hyperdx_team(["globex-staff"], "entra") == "customer-globex"

    def test_a_system_admin_with_org_markers_keeps_the_platform_team(self, stores):
        """Platform roles win at system scope, as the CH group bindings decide."""
        _, groups = stores
        groups.update("dfe-admins", org_ids=["acme"])
        jit = JitProvisioner(account_store=stores[0], group_store=groups)
        assert jit.resolve_hyperdx_team(["dfe-admins"], "entra") == "dfe-admin"


class TestOrgIdsFromGroupGuids:
    def test_org_ids_resolve_through_the_source_id(self, stores, audit_events):
        accounts, groups = stores
        groups.update("acme-viewers", source_id="7b1d0f3e-0000-4000-8000-000000000001")
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        jit.ensure_account("guid-123", ["7b1d0f3e-0000-4000-8000-000000000001"], "entra")

        assert created_org_ids(audit_events) == [["acme"]]

    def test_an_org_scoped_group_without_org_ids_audits_its_owning_org(self, stores, audit_events):
        accounts, groups = stores
        groups.create(
            "globex-viewers",
            roles=["org_viewer"],
            scope="org:globex",
            source_provider="entra",
            source_id="globex-viewers",
        )
        jit = JitProvisioner(account_store=accounts, group_store=groups)

        jit.ensure_account("guid-123", ["globex-viewers"], "entra")

        assert created_org_ids(audit_events) == [["globex"]]


class VanishedRaceAccountStore(AccountStore):
    """A real store where the account that took the name is gone by the time it is looked up.

    Another request created it and a third deleted it, so the create is refused
    for a name nothing holds.
    """

    def create(self, username, password, **fields):
        raise ValueError(f"Account already exists: {username}")


class TestAStoreFaultIsNotARefusal:
    """A write the store cannot make is a service fault, never a refusal of the identity."""

    def test_a_failed_stamp_leaves_no_account_to_refuse_the_next_login(self, tmp_path, stores):
        _, groups = stores
        failing = StampFailingAccountStore(tmp_path / "accounts")

        with pytest.raises(OSError, match="No space left on device"):
            JitProvisioner(account_store=failing, group_store=groups).ensure_account(
                "kim@example.com", ["dfe-admins"], "entra"
            )

        assert failing.get("kim-example-com") is None
        healthy = AccountStore(tmp_path / "accounts")
        account = JitProvisioner(account_store=healthy, group_store=groups).ensure_account(
            "kim@example.com", ["dfe-admins"], "entra"
        )
        assert account.source_provider == "entra"
        assert account.subject == "kim@example.com"

    def test_a_refused_create_for_a_name_nothing_holds_is_not_a_race(self, tmp_path, stores):
        _, groups = stores
        jit = JitProvisioner(
            account_store=VanishedRaceAccountStore(tmp_path / "accounts"), group_store=groups
        )

        with pytest.raises(ValueError, match="Account already exists") as raised:
            jit.ensure_account("kim@example.com", ["dfe-admins"], "entra")

        assert not isinstance(raised.value, AuthenticationError)


def _change_before_the_next_write(monkeypatch, accounts: AccountStore, username: str, change):
    """Run *change* once, just ahead of the next locked write of *username*, as another request does."""
    real, pending = AccountStore._changing, [change]

    @contextmanager
    def changing(self, name):
        if name == username and pending:
            pending.pop()()
        with real(self, name) as held:
            yield held

    monkeypatch.setattr(AccountStore, "_changing", changing)


class TestALinkedSignInKeepsWhatAnotherRequestWrote:
    @pytest.mark.parametrize(
        ("asserted", "decision"),
        [
            (["dfe-analysts"], contextlib.nullcontext()),
            (["unlinked-team"], pytest.raises(JitNoRoleError)),
        ],
        ids=["admitted", "no role"],
    )
    def test_a_login_keeps_a_sign_in_added_while_it_wrote(
        self, stores, monkeypatch, asserted, decision
    ):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        added = make_linked_identity(key="g-1", provider="google", subject="g-1")

        def add() -> None:
            held = present(accounts.get("jane-okta")).identities
            accounts.update("jane-okta", identities=[*held, added])

        _change_before_the_next_write(monkeypatch, accounts, "jane-okta", add)
        with decision:
            jit.ensure_account(ENTRA_SUBJECT, asserted, "entra", email=JANE)

        kept = [i.key for i in present(accounts.get("jane-okta")).identities]
        assert kept == [ENTRA_SUBJECT, "g-1"]

    def test_a_login_without_a_role_does_not_bring_back_an_unlinked_sign_in(
        self, stores, monkeypatch
    ):
        accounts, groups = stores
        jit = _linked_jane(accounts=accounts, groups=groups)
        _change_before_the_next_write(
            monkeypatch, accounts, "jane-okta", lambda: accounts.update("jane-okta", identities=[])
        )

        with pytest.raises(JitNoRoleError):
            jit.ensure_account(ENTRA_SUBJECT, ["unlinked-team"], "entra", email=JANE)

        assert present(accounts.get("jane-okta")).identities == []

    def test_a_link_keeps_a_sign_in_added_while_it_wrote(self, stores, monkeypatch):
        accounts, groups = stores
        accounts.create("jane-okta", "", email=JANE)
        accounts.update(
            "jane-okta", email_verified=True, external=True, source_provider="okta", subject="00u1"
        )
        jit = make_jit_provisioner(account_store=accounts, group_store=groups)
        added = make_linked_identity(key="g-1", provider="google", subject="g-1")
        _change_before_the_next_write(
            monkeypatch,
            accounts,
            "jane-okta",
            lambda: accounts.update("jane-okta", identities=[added]),
        )

        jit.ensure_account(
            ENTRA_SUBJECT, ["dfe-analysts"], "entra", email=JANE, email_verified=True
        )

        kept = [i.key for i in present(accounts.get("jane-okta")).identities]
        assert kept == ["g-1", ENTRA_SUBJECT]
