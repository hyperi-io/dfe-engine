#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_oidc/rp_cases.py
#  Purpose:      Case tables for OIDC relying-party claim handling
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Case tables for OIDC relying-party claim handling."""

from __future__ import annotations

import json
from typing import Any, TypedDict

from dfe_engine.auth.oidc.models import OIDCProvider
from dfe_engine.auth.oidc.rp import NormalizedIdentity
from tests.unit.test_auth.factories import make_normalized_identity, make_oidc_provider

OKTA_SUBJECT = "00u15mxs3ecygt7oj698"

OKTA_USERINFO = {
    "sub": OKTA_SUBJECT,
    "email": "jane@corp.com",
    "groups": ["dfe-admins"],
    "name": "Jane Citizen",
    "preferred_username": "jane@corp.com",
}


class ExtractIdentityCase(TypedDict):
    id: str
    claims: dict[str, Any]
    expected_identity: NormalizedIdentity
    provider: OIDCProvider


class FillFromUserinfoEndpointCase(TypedDict):
    id: str
    advertise_userinfo: bool
    expected_claims: dict[str, Any]
    id_token_claims: dict[str, Any]
    token: dict[str, Any]
    userinfo_body: str
    userinfo_status: int


class MergeUserinfoClaimsCase(TypedDict):
    id: str
    expected_claims: dict[str, Any]
    id_token_claims: dict[str, Any]
    userinfo_claims: dict[str, Any]


class MergeUserinfoClaimsSubjectMismatchCase(TypedDict):
    id: str
    id_token_claims: dict[str, Any]
    userinfo_claims: dict[str, Any]


class NeedsDirectoryGroupsCase(TypedDict):
    id: str
    expected_needs: bool
    identity: NormalizedIdentity
    provider: OIDCProvider


EXTRACT_IDENTITY_CASES: list[ExtractIdentityCase] = [
    {
        "id": "generic_default_groups_claim",
        "claims": {
            "sub": "alice@example.com",
            "aud": "dfe",
            "email": "alice@example.com",
            "groups": ["soc", "admins"],
        },
        "expected_identity": make_normalized_identity(
            email="alice@example.com", groups=["soc", "admins"], subject="alice@example.com"
        ),
        "provider": make_oidc_provider(),
    },
    {
        "id": "okta_default_groups_claim",
        "claims": {
            "sub": "00u1abc",
            "email": "bob@acme.com",
            "groups": ["Everyone", "dfe-analysts"],
        },
        "expected_identity": make_normalized_identity(
            email="bob@acme.com", groups=["Everyone", "dfe-analysts"], subject="00u1abc"
        ),
        "provider": make_oidc_provider(issuer="https://acme.okta.com", type="okta"),
    },
    {
        "id": "custom_groups_claim_name",
        "claims": {"sub": "guid-123", "email": "carol@acme.com", "roles": ["group-guid-a"]},
        "expected_identity": make_normalized_identity(
            email="carol@acme.com", groups=["group-guid-a"], subject="guid-123"
        ),
        "provider": make_oidc_provider(
            groups={"claim_name": "roles", "mode": "token_claim"},
            issuer="https://login.microsoftonline.com/tid/v2.0",
            type="entra_id",
        ),
    },
    {
        "id": "manual_mode_ignores_groups_claim",
        "claims": {"sub": "dave", "email": "dave@acme.com", "groups": ["dfe-admins"]},
        "expected_identity": make_normalized_identity(email="dave@acme.com", subject="dave"),
        "provider": make_oidc_provider(groups={"mode": "manual"}, type="okta"),
    },
    {
        "id": "manual_mode_ignores_overage_marker",
        "claims": {
            "sub": "pairwise-sub",
            "_claim_names": {"groups": "src1"},
            "email": "big@acme.com",
        },
        "expected_identity": make_normalized_identity(email="big@acme.com", subject="pairwise-sub"),
        "provider": make_oidc_provider(
            groups={"mode": "manual"},
            issuer="https://login.microsoftonline.com/tid/v2.0",
            type="entra_id",
        ),
    },
    {
        "id": "comma_separated_groups_string",
        "claims": {"sub": "x", "email": "x@y.z", "groups": " soc , admins "},
        "expected_identity": make_normalized_identity(
            email="x@y.z", groups=["soc", "admins"], subject="x"
        ),
        "provider": make_oidc_provider(),
    },
    {
        "id": "single_string_group_with_spaces_is_one_group",
        "claims": {"sub": "x", "email": "x@y.z", "groups": "SOC Analysts"},
        "expected_identity": make_normalized_identity(
            email="x@y.z", groups=["SOC Analysts"], subject="x"
        ),
        "provider": make_oidc_provider(),
    },
    {
        "id": "comma_separated_groups_keep_inner_spaces",
        "claims": {"sub": "x", "email": "x@y.z", "groups": "SOC Analysts, Domain Admins,,"},
        "expected_identity": make_normalized_identity(
            email="x@y.z", groups=["SOC Analysts", "Domain Admins"], subject="x"
        ),
        "provider": make_oidc_provider(),
    },
    {
        "id": "non_string_non_list_groups_claim_is_empty",
        "claims": {"sub": "x", "email": "x@y.z", "groups": 7},
        "expected_identity": make_normalized_identity(email="x@y.z", subject="x"),
        "provider": make_oidc_provider(),
    },
    {
        "id": "only_sub_yields_defaults",
        "claims": {"sub": "only-sub"},
        "expected_identity": make_normalized_identity(subject="only-sub"),
        "provider": make_oidc_provider(),
    },
    {
        "id": "entra_group_overage_marker",
        "claims": {
            "sub": "pairwise-sub",
            "_claim_names": {"groups": "src1"},
            "_claim_sources": {
                "src1": {"endpoint": "https://graph.microsoft.com/v1.0/users/oid/getMemberObjects"}
            },
            "email": "big@acme.com",
            "oid": "00000000-user-oid",
        },
        "expected_identity": make_normalized_identity(
            email="big@acme.com", groups_overflowed=True, subject="pairwise-sub"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "entra_groups_array_is_not_overage",
        "claims": {"sub": "s", "email": "a@b.c", "groups": ["guid-a", "guid-b"]},
        "expected_identity": make_normalized_identity(
            email="a@b.c", groups=["guid-a", "guid-b"], subject="s"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "name_claim_wins_over_preferred_username",
        "claims": OKTA_USERINFO,
        "expected_identity": make_normalized_identity(
            email="jane@corp.com", groups=["dfe-admins"], name="Jane Citizen", subject=OKTA_SUBJECT
        ),
        "provider": make_oidc_provider(issuer="https://acme.okta.com", type="okta"),
    },
    {
        "id": "preferred_username_when_no_name",
        "claims": {"sub": "entra-subject-1", "preferred_username": "dfe-admin@entra.example.com"},
        "expected_identity": make_normalized_identity(
            email="dfe-admin@entra.example.com",
            name="dfe-admin@entra.example.com",
            subject="entra-subject-1",
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "empty_name_falls_back_to_preferred_username",
        "claims": {"sub": "s", "name": "", "preferred_username": "jane"},
        "expected_identity": make_normalized_identity(name="jane", subject="s"),
        "provider": make_oidc_provider(),
    },
    {
        "id": "whitespace_name_falls_back_to_preferred_username",
        "claims": {"sub": "s", "name": "   ", "preferred_username": " jane "},
        "expected_identity": make_normalized_identity(name="jane", subject="s"),
        "provider": make_oidc_provider(),
    },
    {
        "id": "non_string_name_is_ignored",
        "claims": {"sub": "s", "name": {"given": "Jane"}, "preferred_username": "jane"},
        "expected_identity": make_normalized_identity(name="jane", subject="s"),
        "provider": make_oidc_provider(),
    },
    {
        "id": "a_username_that_is_not_an_address_leaves_email_blank",
        "claims": {"sub": "kc-subject-1", "preferred_username": "jdoe"},
        "expected_identity": make_normalized_identity(name="jdoe", subject="kc-subject-1"),
        "provider": make_oidc_provider(issuer="https://sso.acme.com/realms/dfe"),
    },
    {
        "id": "a_upn_that_is_not_an_address_leaves_email_blank",
        "claims": {"sub": "guid-123", "upn": "ACME\\jdoe"},
        "expected_identity": make_normalized_identity(subject="guid-123"),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "a_bare_username_falls_through_to_an_address_upn",
        "claims": {"sub": "guid-123", "preferred_username": "jdoe", "upn": "jdoe@acme.com"},
        "expected_identity": make_normalized_identity(
            email="jdoe@acme.com", name="jdoe", subject="guid-123"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "email_falls_back_to_upn_without_preferred_username",
        "claims": {"sub": "guid-123", "upn": "dfe-admin@entra.example.com"},
        "expected_identity": make_normalized_identity(
            email="dfe-admin@entra.example.com", subject="guid-123"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "email_claim_wins_over_fallbacks",
        "claims": {
            "sub": "guid-123",
            "email": "real@acme.com",
            "preferred_username": "upn@entra.example.com",
            "upn": "upn@entra.example.com",
        },
        "expected_identity": make_normalized_identity(
            email="real@acme.com", name="upn@entra.example.com", subject="guid-123"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "empty_email_claim_falls_through",
        "claims": {
            "sub": "guid-123",
            "email": "",
            "preferred_username": "dfe-admin@entra.example.com",
        },
        "expected_identity": make_normalized_identity(
            email="dfe-admin@entra.example.com",
            name="dfe-admin@entra.example.com",
            subject="guid-123",
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "email_verified_vouches_for_the_email",
        "claims": {"sub": "00u2", "email": "jane@corp.com", "email_verified": True},
        "expected_identity": make_normalized_identity(
            email="jane@corp.com", email_verified=True, subject="00u2"
        ),
        "provider": make_oidc_provider(issuer="https://acme.okta.com", type="okta"),
    },
    {
        "id": "email_verified_sent_as_a_string",
        "claims": {"sub": "00u2", "email": "jane@corp.com", "email_verified": " True "},
        "expected_identity": make_normalized_identity(
            email="jane@corp.com", email_verified=True, subject="00u2"
        ),
        "provider": make_oidc_provider(issuer="https://acme.okta.com", type="okta"),
    },
    {
        "id": "email_verified_false",
        "claims": {"sub": "00u2", "email": "jane@corp.com", "email_verified": False},
        "expected_identity": make_normalized_identity(email="jane@corp.com", subject="00u2"),
        "provider": make_oidc_provider(issuer="https://acme.okta.com", type="okta"),
    },
    {
        "id": "entra_xms_edov_vouches_for_the_email",
        "claims": {"sub": "pairwise-sub", "email": "jane@corp.com", "xms_edov": True},
        "expected_identity": make_normalized_identity(
            email="jane@corp.com", email_verified=True, subject="pairwise-sub"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "entra_email_without_xms_edov_is_unverified",
        "claims": {"sub": "pairwise-sub", "email": "jane@corp.com"},
        "expected_identity": make_normalized_identity(
            email="jane@corp.com", subject="pairwise-sub"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
    {
        "id": "username_fallback_is_never_verified",
        "claims": {"sub": "pairwise-sub", "email_verified": True, "upn": "jane@corp.com"},
        "expected_identity": make_normalized_identity(
            email="jane@corp.com", subject="pairwise-sub"
        ),
        "provider": make_oidc_provider(
            issuer="https://login.microsoftonline.com/tid/v2.0", type="entra_id"
        ),
    },
]

FILL_FROM_USERINFO_ENDPOINT_CASES: list[FillFromUserinfoEndpointCase] = [
    {
        "id": "fills_profile_claims_but_not_groups",
        "advertise_userinfo": True,
        "expected_claims": {
            "sub": OKTA_SUBJECT,
            "aud": "dfe",
            "email": "jane@corp.com",
            "name": "Jane Citizen",
            "preferred_username": "jane@corp.com",
        },
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "token": {"access_token": "at", "token_type": "Bearer"},
        "userinfo_body": json.dumps(OKTA_USERINFO),
        "userinfo_status": 200,
    },
    {
        "id": "no_userinfo_endpoint_advertised",
        "advertise_userinfo": False,
        "expected_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "token": {"access_token": "at", "token_type": "Bearer"},
        "userinfo_body": json.dumps(OKTA_USERINFO),
        "userinfo_status": 200,
    },
    {
        "id": "userinfo_server_error",
        "advertise_userinfo": True,
        "expected_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "token": {"access_token": "at", "token_type": "Bearer"},
        "userinfo_body": json.dumps(OKTA_USERINFO),
        "userinfo_status": 500,
    },
    {
        "id": "userinfo_body_not_json",
        "advertise_userinfo": True,
        "expected_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "token": {"access_token": "at", "token_type": "Bearer"},
        "userinfo_body": "<html>sign in</html>",
        "userinfo_status": 200,
    },
    {
        "id": "userinfo_for_another_subject",
        "advertise_userinfo": True,
        "expected_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "token": {"access_token": "at", "token_type": "Bearer"},
        "userinfo_body": json.dumps({**OKTA_USERINFO, "sub": "00uattacker"}),
        "userinfo_status": 200,
    },
    {
        "id": "access_token_expired_without_refresh_token",
        "advertise_userinfo": True,
        "expected_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "token": {"access_token": "at", "expires_at": 1, "token_type": "Bearer"},
        "userinfo_body": json.dumps(OKTA_USERINFO),
        "userinfo_status": 200,
    },
]

MERGE_USERINFO_CLAIMS_CASES: list[MergeUserinfoClaimsCase] = [
    {
        "id": "thin_id_token_gets_profile_claims_only",
        "expected_claims": {
            "sub": OKTA_SUBJECT,
            "aud": "dfe",
            "email": "jane@corp.com",
            "name": "Jane Citizen",
            "preferred_username": "jane@corp.com",
        },
        "id_token_claims": {"sub": OKTA_SUBJECT, "aud": "dfe"},
        "userinfo_claims": OKTA_USERINFO,
    },
    {
        "id": "id_token_value_wins_on_conflict",
        "expected_claims": {"sub": "s", "email": "signed@corp.com", "name": "Jane Citizen"},
        "id_token_claims": {"sub": "s", "email": "signed@corp.com"},
        "userinfo_claims": {"sub": "s", "email": "other@corp.com", "name": "Jane Citizen"},
    },
    {
        "id": "blank_id_token_claim_is_filled",
        "expected_claims": {"sub": "s", "name": "Jane Citizen"},
        "id_token_claims": {"sub": "s", "name": "  "},
        "userinfo_claims": {"sub": "s", "name": "Jane Citizen"},
    },
    {
        "id": "non_string_userinfo_claim_is_ignored",
        "expected_claims": {"sub": "s", "preferred_username": "jane"},
        "id_token_claims": {"sub": "s"},
        "userinfo_claims": {"sub": "s", "name": {"given": "Jane"}, "preferred_username": "jane"},
    },
    {
        "id": "userinfo_with_only_sub_changes_nothing",
        "expected_claims": {"sub": "s", "aud": "dfe"},
        "id_token_claims": {"sub": "s", "aud": "dfe"},
        "userinfo_claims": {"sub": "s"},
    },
    {
        "id": "userinfo_email_brings_its_proof",
        "expected_claims": {"sub": "s", "email": "jane@corp.com", "email_verified": True},
        "id_token_claims": {"sub": "s", "email_verified": False},
        "userinfo_claims": {"sub": "s", "email": "jane@corp.com", "email_verified": True},
    },
    {
        "id": "userinfo_email_without_proof_drops_the_token_proof",
        "expected_claims": {"sub": "s", "email": "jane@corp.com"},
        "id_token_claims": {"sub": "s", "xms_edov": True},
        "userinfo_claims": {"sub": "s", "email": "jane@corp.com"},
    },
    {
        "id": "userinfo_fills_the_proof_of_the_same_email",
        "expected_claims": {"sub": "s", "email": "Jane@corp.com", "email_verified": True},
        "id_token_claims": {"sub": "s", "email": "Jane@corp.com"},
        "userinfo_claims": {"sub": "s", "email": "jane@corp.com", "email_verified": True},
    },
    {
        "id": "emails_compare_with_ascii_case_folding",
        "expected_claims": {"sub": "s", "email": "kaz@corp.com"},
        "id_token_claims": {"sub": "s", "email": "kaz@corp.com"},
        "userinfo_claims": {"sub": "s", "email": "\u212aaz@corp.com", "email_verified": True},
    },
    {
        "id": "id_token_email_keeps_its_own_proof",
        "expected_claims": {"sub": "s", "email": "a@corp.com", "email_verified": False},
        "id_token_claims": {"sub": "s", "email": "a@corp.com", "email_verified": False},
        "userinfo_claims": {"sub": "s", "email": "b@corp.com", "email_verified": True},
    },
]

MERGE_USERINFO_CLAIMS_SUBJECT_MISMATCH_CASES: list[MergeUserinfoClaimsSubjectMismatchCase] = [
    {
        "id": "different_subject",
        "id_token_claims": {"sub": OKTA_SUBJECT},
        "userinfo_claims": {"sub": "00uattacker", "name": "Someone Else"},
    },
    {
        "id": "userinfo_without_subject",
        "id_token_claims": {"sub": OKTA_SUBJECT},
        "userinfo_claims": {"name": "Jane Citizen"},
    },
]

NEEDS_DIRECTORY_GROUPS_CASES: list[NeedsDirectoryGroupsCase] = [
    {
        "id": "token_groups_present",
        "expected_needs": False,
        "identity": make_normalized_identity(groups=["soc"], subject="s"),
        "provider": make_oidc_provider(type="okta"),
    },
    {
        "id": "entra_overage",
        "expected_needs": True,
        "identity": make_normalized_identity(groups_overflowed=True, subject="s"),
        "provider": make_oidc_provider(type="entra_id"),
    },
    {
        "id": "api_mode_enrich_on_login",
        "expected_needs": True,
        "identity": make_normalized_identity(subject="s"),
        "provider": make_oidc_provider(
            groups={"enrich_on_login": True, "mode": "api"}, type="google"
        ),
    },
    {
        "id": "api_mode_without_enrich_on_login",
        "expected_needs": False,
        "identity": make_normalized_identity(subject="s"),
        "provider": make_oidc_provider(groups={"mode": "api"}, type="okta"),
    },
    {
        "id": "enrich_on_login_outside_api_mode_is_ignored",
        "expected_needs": False,
        "identity": make_normalized_identity(subject="s"),
        "provider": make_oidc_provider(
            groups={"enrich_on_login": True, "mode": "manual"}, type="okta"
        ),
    },
]
