#  Project:      dfe-engine
#  File:         auth/oidc/models.py
#  Purpose:      Pydantic models for OIDC provider configuration and group resolution
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Pydantic models for OIDC provider registry.

Providers are stored as YAML files -- one per provider.  The provider name
is the filename stem and is NOT stored inside the YAML body.

Supported provider types:
    generic   -- Any OIDC-compliant IdP. Groups resolved from token claims only.
    google    -- Google Workspace. Each login's groups read from Cloud Identity with the user's token.
    entra_id  -- Microsoft Entra ID (Azure AD). Supports Graph API group sync.
    okta      -- Okta. Supports API-based group resolution.

Group resolution modes:
    manual       -- Group membership managed manually in dfe-engine. The token's groups are ignored and nothing syncs.
    token_claim  -- Groups extracted from a named OIDC token claim at login time (the default).
    api          -- Groups fetched from the provider's admin API on a schedule.
"""

import re
from collections.abc import Iterable
from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, Field, WithJsonSchema, field_validator, model_validator

from dfe_engine.names import ascii_fold

# ---------------------------------------------------------------------------
# Group sync status
# ---------------------------------------------------------------------------

FixedSyncStatus = Literal["", "ok", "error", "not_configured", "user_token"]
"""Every ``last_sync_status`` a sync writes but a partial one.

- ``""``: the provider has never synced.
- ``ok``: every group synced.
- ``error``: the sync failed, and ``sync_error`` says why.
- ``not_configured``: the provider has no directory credential to list with.
- ``user_token``: each login reads its own groups, so there is no directory to sync.
"""

PARTIAL_SYNC_PREFIX = "partial: "
"""How ``last_sync_status`` opens when a sync skipped groups, before how many and why."""

SyncStatus = Annotated[
    str,
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "string", "enum": list(get_args(FixedSyncStatus))},
                {"type": "string", "pattern": f"^{PARTIAL_SYNC_PREFIX}"},
            ]
        }
    ),
]
"""A ``last_sync_status``, published as its values and read as any string, so any stored one loads."""

# ---------------------------------------------------------------------------
# Group resolution configuration
# ---------------------------------------------------------------------------

_GroupResolutionMode = Literal["manual", "token_claim", "api"]
_ProviderType = Literal["generic", "google", "entra_id", "okta"]

# Google and Entra fail a login that asks for `groups`. Google's groups are read with the login's own Cloud Identity scope, and dex and Okta emit the groups claim only when it is requested.
_DEFAULT_SCOPES: dict[_ProviderType, str] = {
    "entra_id": "openid email profile",
    "generic": "openid email profile groups",
    "google": "openid email profile https://www.googleapis.com/auth/cloud-identity.groups.readonly",
    "okta": "openid email profile groups",
}

# The scopes field's default before it followed the type, sorted. Every provider saved then stores it.
_LEGACY_DEFAULT_SCOPES = ("email", "groups", "openid", "profile")

# okta and generic still default to that set, so only these types fail a login on it.
_LEGACY_REPAIRED_TYPES = frozenset({"entra_id", "google"})

_EMAIL_DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}\Z")


def _folded_domains(*, domains: Iterable[str]) -> list[str]:
    """The domains stripped, with ASCII letters in lower case, blanks and repeats dropped, in first-seen order."""
    folded = (ascii_fold(domain.strip()).decode(errors="surrogatepass") for domain in domains)
    return list(dict.fromkeys(domain for domain in folded if domain))


def checked_email_domains(*, domains: Iterable[str]) -> list[str]:
    """The domains folded, refused unless each is a bare domain such as ``corp.com``."""
    folded = _folded_domains(domains=domains)
    refused = [domain for domain in folded if not (_EMAIL_DOMAIN.match(domain))]
    if refused:
        names = ", ".join(repr(domain) for domain in refused)
        raise ValueError(f"must be bare domains such as 'corp.com', not {names}")
    return folded


class GroupResolutionConfig(BaseModel):
    """Configuration for how group membership is resolved from a provider.

    Fields that are provider-specific are only relevant when the matching
    provider type is active.  They are stored in the same model for
    simplicity -- unused fields default to empty strings.
    """

    mode: _GroupResolutionMode = "token_claim"
    """How groups are resolved: manual, token_claim, or api."""

    claim_name: str = "groups"
    """Token claim name containing group identifiers (used by token_claim mode)."""

    sync_interval: int = 3600
    """Seconds between API-based group sync cycles (used by api mode)."""

    enrich_on_login: bool = False
    """Fetch the user's groups from the directory API at each login.

    Needed by providers that do NOT put group membership in the token at all -
    Google Workspace is the case: its id_token carries no groups claim, so the
    only way to know a user's groups is to ask its directory for them at login,
    with the user's own token. When set (with ``mode == "api"``) the RP calls the adapter's
    ``resolve_user_groups`` and the directory result is authoritative. Entra's
    >200 overage is handled automatically without this flag (the token's overage
    marker triggers the same enrichment). A provider that reliably delivers
    groups in-token (dex, okta) leaves this off."""

    # -- Directory backend selection (test / CI hook) --
    directory_backend: Literal["live", "mock"] = "live"
    """Which directory backend api-mode enrichment uses.

    ``live`` hits the real provider API (Graph / Admin SDK / Okta). ``mock``
    selects the in-process Surface-B directory: a deterministic, offline group
    directory read from a JSON fixture, so api-mode and the Entra >200 overage
    path can be exercised in CI without a live tenant. This is a TEST/CI hook and
    is deliberately NOT settable through the provider admin API - flip it in the
    provider YAML only. Never ``mock`` in a real deployment."""

    mock_directory_env: str = "DFE_ENGINE_OIDC_MOCK_DIRECTORY"
    """Env var name whose value is the path to the Surface-B directory JSON fixture.

    Read only when ``directory_backend == 'mock'``. A path is not a secret, but it
    is still named indirectly via an env var to match the rest of this config and
    to keep absolute test paths out of committed YAML."""

    # -- Google Workspace (api mode): an optional service account. Logins need none --
    service_account_json_env: str = ""
    """Env var name holding the Google service account JSON credentials."""

    service_account_json_path: str = ""
    """DfeSecrets path holding the Google service account JSON - a path, never the JSON."""

    domain: str = ""
    """Google Workspace primary domain (e.g. 'example.com') the service account syncs and probes."""

    # -- Microsoft Entra ID (api mode and the >200 group overage lookup) --
    tenant_id: str = ""
    """The Entra ID tenant ID itself - it is not secret, so it is held in the clear. ``tenant_id_env`` still resolves it when this is empty."""

    tenant_id_env: str = ""
    """Env var name holding the Entra ID tenant ID."""

    client_secret_env: str = ""
    """Env var name holding the Entra ID application client secret. The login client secret is used when neither this nor ``client_secret_path`` is set."""

    client_secret_path: str = ""
    """DfeSecrets path holding the Entra ID application client secret."""

    # -- Okta (api mode) --
    api_token_env: str = ""
    """Env var name holding the Okta API token."""

    api_token_path: str = ""
    """DfeSecrets path holding the Okta API token."""

    okta_domain: str = ""
    """Okta organisation domain (e.g. 'example.okta.com')."""


# ---------------------------------------------------------------------------
# OIDC provider
# ---------------------------------------------------------------------------


class OIDCProvider(BaseModel):
    """An OIDC identity provider configuration.

    The provider name is the filename stem of the YAML file -- it is NOT
    stored as a field here.  Secret material is stored as a PATH into the
    DfeSecrets interface or as the NAME of an env var, never as the value itself.
    """

    type: _ProviderType = "generic"
    """Provider implementation type."""

    org: str = ""
    """The org whose provider this is: its sign-ins land in that org as viewers and link only to that org's accounts. Empty is a platform provider."""

    enabled: bool = True
    """Whether this provider is active."""

    display_name: str = ""
    """Human-readable label shown in UI provider selection."""

    issuer: str = ""
    """OIDC issuer URL (e.g. 'https://accounts.google.com')."""

    client_id: str = ""
    """The OIDC client ID itself - it is not secret, so it is held in the clear.

    ``client_id_env`` still resolves it when this is empty, so a deployment that
    injects the id through the environment keeps working."""

    client_id_env: str = ""
    """Env var name holding the OIDC client ID."""

    client_secret_env: str = ""
    """Env var name holding the OIDC client secret used in the RP auth-code exchange.

    Distinct from ``GroupResolutionConfig.client_secret_env`` (that one backs the
    Entra Graph API sync). This one is the confidential-client secret the engine
    presents to the IdP token endpoint when terminating the login flow.
    """

    client_secret_path: str = ""
    """DfeSecrets path holding the RP client secret - a path, never the secret."""

    scopes: str = ""
    """Space-separated OAuth scopes requested at login. ``openid`` is mandatory.

    Left empty, it is filled with the provider type's default on load: ``openid
    email profile``, plus ``groups`` for ``generic`` and ``okta``, and the Cloud
    Identity groups read scope for ``google``."""

    groups: GroupResolutionConfig = Field(default_factory=GroupResolutionConfig)
    """Group resolution configuration for this provider."""

    trusted_email_domains: list[str] = Field(default_factory=list)
    """Email domains this provider vouches for, so a first sign-in can link to the account holding its email.

    The email must also be verified (``email_verified``, or ``xms_edov`` from Entra). Empty links nothing."""

    created_at: str = ""
    """ISO 8601 UTC timestamp of initial creation."""

    last_sync_at: str = ""
    """ISO 8601 UTC timestamp of most recent group sync (api mode only)."""

    last_sync_status: SyncStatus = ""
    """How the most recent sync ended.

    One of :data:`FixedSyncStatus`, or :data:`PARTIAL_SYNC_PREFIX` followed by the skips."""

    sync_error: str = ""
    """Error message from the most recent failed sync, if any."""

    @field_validator("trusted_email_domains")
    @classmethod
    def _fold_trusted_email_domains(cls, value: list[str]) -> list[str]:
        """Store the domains folded and once each, so a sign-in's domain matches by equality."""
        return _folded_domains(domains=value)

    @model_validator(mode="after")
    def _fill_default_scopes(self) -> Self:
        """Give a provider with no scopes configured the ones its type needs.

        A google or entra_id provider still holding the old field default never
        had its scopes set by an operator, and both IdPs fail a login that asks
        for its ``groups`` scope, so it counts as unset too.
        """
        stored = self.scopes.split()
        legacy = (
            self.type in _LEGACY_REPAIRED_TYPES and tuple(sorted(stored)) == _LEGACY_DEFAULT_SCOPES
        )
        if not stored or legacy:
            self.scopes = _DEFAULT_SCOPES[self.type]
        return self

    @model_validator(mode="after")
    def _a_generic_provider_has_no_directory_to_enrich_from(self) -> Self:
        """Refuse a generic provider that reads its users' groups from a directory at login.

        A generic provider has no directory API, so every login would read no groups and,
        a directory answer being authoritative, lose the ones its token carries. The
        provider API refuses this too, and a provider file written past it must not load.
        """
        groups = self.groups
        if self.type == "generic" and groups.mode == "api" and groups.enrich_on_login:
            raise ValueError(
                "a 'generic' provider has no directory API, so groups.enrich_on_login "
                "cannot be set with groups.mode 'api'"
            )
        return self


# ---------------------------------------------------------------------------
# Group information returned from provider APIs
# ---------------------------------------------------------------------------


class GroupInfo(BaseModel):
    """A group record fetched from a provider's API.

    Used as the return type of ``OIDCGroupAdapter.list_all_groups`` and
    ``OIDCGroupAdapter.resolve_user_groups``.  The ``id`` is the identifier the
    provider's sign-ins assert for the group, which a stored group links on
    (Google group id, Entra ID object ID, Okta group name).
    """

    id: str
    """The identifier a sign-in through the provider asserts for the group."""

    name: str
    """Display name of the group."""

    email: str = ""
    """Group email address (where supported by the provider)."""

    description: str = ""
    """Group description (where supported by the provider)."""
