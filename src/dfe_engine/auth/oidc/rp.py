#  Project:      dfe-engine
#  File:         auth/oidc/rp.py
#  Purpose:      OIDC Relying-Party - terminate the IdP login, normalize identity
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The DFE engine's OIDC Relying-Party (RP).

The engine is the RP and the SINGLE token issuer. An external IdP (Google,
Okta, Entra, or any OIDC-compliant provider) performs the interactive login;
the engine terminates the OIDC auth-code flow, validates the IdP's id_token
(signature/nonce/aud/exp against the IdP JWKS, done by Authlib), extracts the
identity (sub/email/name/groups), and then RE-MINTS its own ES384 engine token via
``JwtAuthority``. Downstream apps only ever see the engine-issued token - the
external IdP's RS256 token never leaves the engine<->IdP leg.

Config never holds a secret: it holds the client_id in the clear, a PATH into
the DfeSecrets interface, and the NAME of an env var. The RP resolves the real
client_id/client_secret at registration time, store before env, so a secret
written through the provider API takes effect without a restart.

Claim extraction is a PURE function (``extract_identity``) kept separate from
the Authlib redirect plumbing so it is unit-testable without a live IdP.
"""

import asyncio
import time
from typing import TYPE_CHECKING, Any

from authlib.integrations.starlette_client import OAuth
from pydantic import BaseModel
from scalo.logger import logger

from dfe_engine.auth.oidc.credential_env import resolve_credential
from dfe_engine.http_errors import describe_http_error
from dfe_engine.names import ascii_fold
from dfe_engine.outbound_tls import PUBLIC_SAAS, OutboundTls
from dfe_engine.settings import AuthSettings

if TYPE_CHECKING:
    from starlette.requests import Request

    from dfe_engine.auth.oidc.models import OIDCProvider
    from dfe_engine.auth.oidc.registry import OIDCProviderRegistry
    from dfe_engine.secrets import DfeSecrets

# Claims a userinfo response may fill. Groups stay ID-token-only because they decide roles.
_USERINFO_FILL_CLAIMS = ("email", "name", "preferred_username")

# Claims that vouch for ``email``: the OIDC standard one and Entra's optional domain-owner claim.
_EMAIL_PROOF_CLAIMS = ("email_verified", "xms_edov")

DIRECTORY_GROUPS_FALLBACKS = "auth_oidc_login_directory_fallbacks_total"
DIRECTORY_GROUPS_REFUSALS = "auth_oidc_login_directory_refusals_total"

# The settings default, for an RP built without the engine's settings.
DEFAULT_DIRECTORY_DEADLINE_SECONDS: float = AuthSettings.model_fields[
    "oidc_login_directory_deadline_seconds"
].default


class LoginMetrics:
    """The OIDC login's instruments, or a no-op set when no backend is wired.

    Args:
        manager: a scalo ``MetricsManager`` (anything exposing ``counter``). ``None``
            means no backend, and every record method returns without doing anything.
    """

    def __init__(self, manager: Any | None = None) -> None:
        """Register the counters on *manager*, or nothing when there is none."""
        self._manager = manager
        if manager is None:
            return
        self._fallbacks = manager.counter(
            DIRECTORY_GROUPS_FALLBACKS,
            "OIDC logins whose directory could not answer the group lookup, so the last known groups held",
            ["provider"],
        )
        self._refusals = manager.counter(
            DIRECTORY_GROUPS_REFUSALS,
            "OIDC logins whose directory refused the group lookup, so they held no directory groups",
            ["provider"],
        )

    def directory_fallback(self, provider: str) -> None:
        """Record a login that kept its last known groups because the directory could not answer.

        Args:
            provider: The provider's registry name, so the label is bounded by the
                providers configured.
        """
        if self._manager is None:
            return
        self._fallbacks.labels(provider=provider).inc()

    def directory_refused(self, provider: str) -> None:
        """Record a login judged on no directory groups because the directory refused the lookup.

        Args:
            provider: The provider's registry name, so the label is bounded by the
                providers configured.
        """
        if self._manager is None:
            return
        self._refusals.labels(provider=provider).inc()


class UserinfoSubjectMismatchError(ValueError):
    """The userinfo response names a different subject from the ID token."""


class NormalizedIdentity(BaseModel):
    """The identity extracted from an IdP id_token, before engine re-mint."""

    subject: str
    """The IdP ``sub`` claim - the stable user identifier."""

    email: str = ""
    """The ``email`` claim, else the first of ``preferred_username`` and ``upn`` that holds an ``@``, else empty."""

    email_verified: bool = False
    """The IdP vouches for ``email``: it came from the ``email`` claim with ``email_verified`` or ``xms_edov`` true."""

    name: str = ""
    """The display name: the ``name`` claim, else ``preferred_username``, else empty."""

    groups: list[str] = []
    """Group identifiers pulled from the provider's configured groups claim."""

    groups_overflowed: bool = False
    """True when the IdP signalled a group-claim overage (Entra >200 groups).

    When set, the ``groups`` list did NOT come from the token (the token carried
    only a ``_claim_names`` pointer). The RP fills it by calling the directory
    API. A consumer that only reads ``groups`` need not care - this is a
    diagnostic flag so the enrichment path is observable in logs and tests."""

    auth_time: int | None = None
    """The ID token's ``auth_time``: when the person last entered credentials at the IdP, in epoch seconds."""

    groups_unresolved: bool = False
    """True when the directory gave no answer and the token carried no groups.

    ``groups`` is then unknown rather than empty, so the login judges an existing
    account on the groups it already stores instead of rewriting them to none."""


def _has_group_overage(claims: dict[str, Any], claim_name: str) -> bool:
    """True when the IdP replaced the groups claim with an overage pointer.

    Entra (and other AAD-shaped IdPs) will not put a large group set in the
    token. Instead it emits ``_claim_names: {"groups": "src1"}`` alongside a
    ``_claim_sources`` entry pointing at a Graph endpoint. Detecting the
    ``_claim_names`` entry for the configured groups claim is enough to know the
    membership must be fetched out-of-band. Pure - reads the dict only.
    """
    names = claims.get("_claim_names")
    return isinstance(names, dict) and claim_name in names


def _coerce_groups(raw: Any) -> list[str]:
    """Normalize a raw groups claim into a list of non-empty strings.

    IdPs deliver groups as a JSON array (the common case), or occasionally as a
    single comma separated string. A group name may hold spaces ("SOC Analysts"),
    so a string is never split on whitespace. Anything else yields an empty list.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in raw.split(",") if p.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(g).strip() for g in raw if str(g).strip()]
    return []


def _claim_text(*, claims: dict[str, Any], name: str) -> str:
    """The claim value with surrounding whitespace removed, or empty when absent or not a string."""
    value = claims.get(name)
    return value.strip() if isinstance(value, str) else ""


def _display_name(*, claims: dict[str, Any]) -> str:
    """The ``name`` claim, else ``preferred_username``, else empty."""
    return (_claim_text(claims=claims, name="name")) or (
        _claim_text(claims=claims, name="preferred_username")
    )


def _vouched(*, claims: dict[str, Any], name: str) -> bool:
    """Whether the claim is true, as a JSON boolean or the string ``"true"`` some IdPs send."""
    value = claims.get(name)
    return (value is True) or (isinstance(value, str) and value.strip().casefold() == "true")


def needs_userinfo(*, claims: dict[str, Any], wants_email_proof: bool = False) -> bool:
    """Whether the ID token is too thin: no display name, no email, or no email proof where one is wanted.

    A token with a name and no email would otherwise skip userinfo, and the email
    would fall back to the username claims even where the IdP holds the address.
    Okta's authorization-code ID token carries no ``email_verified``, which only
    its userinfo answers, so a provider trusted for email domains asks for it.
    """
    unproved = (wants_email_proof) and not any(claim in claims for claim in _EMAIL_PROOF_CLAIMS)
    return (
        not (_display_name(claims=claims))
        or not (_claim_text(claims=claims, name="email"))
        or (unproved)
    )


def extract_identity(
    provider: OIDCProvider,
    userinfo_claims: dict[str, Any],
) -> NormalizedIdentity:
    """Pure claim-extraction: map validated id_token claims to a NormalizedIdentity.

    ``sub`` is read from its standard OIDC claim. ``email`` falls back to
    ``preferred_username`` and then ``upn``, taking the first that holds an ``@``:
    Entra emits no ``email`` for a cloud-only user with no mailbox, and its UPN is
    an address, while a bare username such as Keycloak's is not one and leaves the
    email blank. ``email_verified`` holds only for an address from the ``email`` claim
    itself, never one of those fallbacks. The display name is ``name``, falling back to ``preferred_username``. Groups
    come from the claim named by ``provider.groups.claim_name`` (default
    ``groups``), matching the token_claim resolution mode used across the DFE
    auth paths. A provider in ``manual`` mode yields no groups at all, because its users' membership is managed in dfe-engine and the token grants nothing.

    No network calls, no Authlib state - safe to unit-test with a plain dict.

    Args:
        provider: The provider config (drives the groups claim name).
        userinfo_claims: The validated id_token / userinfo claims dict.

    Returns:
        A NormalizedIdentity with subject, email, and groups.
    """
    subject = str(userinfo_claims.get("sub") or "")
    claimed_email = str(userinfo_claims.get("email") or "")
    email = claimed_email
    if not email:
        usernames = (
            str(userinfo_claims.get(claim) or "") for claim in ("preferred_username", "upn")
        )
        email = next((value for value in usernames if "@" in value), "")
    vouched = any(_vouched(claims=userinfo_claims, name=claim) for claim in _EMAIL_PROOF_CLAIMS)
    name = _display_name(claims=userinfo_claims)
    groups = []
    overflowed = False
    if provider.groups.mode != "manual":
        claim_name = provider.groups.claim_name or "groups"
        groups = _coerce_groups(raw=userinfo_claims.get(claim_name))
        overflowed = _has_group_overage(claim_name=claim_name, claims=userinfo_claims)
    raw_auth_time = userinfo_claims.get("auth_time")
    auth_time = (
        int(raw_auth_time)
        if (isinstance(raw_auth_time, (int, float))) and (not isinstance(raw_auth_time, bool))
        else None
    )
    return NormalizedIdentity(
        auth_time=auth_time,
        email=email,
        email_verified=bool(claimed_email) and vouched,
        groups=groups,
        groups_overflowed=overflowed,
        name=name,
        subject=subject,
    )


def needs_directory_groups(*, identity: NormalizedIdentity, provider: OIDCProvider) -> bool:
    """Whether the login must fetch the user's groups from the provider's directory API.

    True for an Entra >200 group overage and for an api-mode provider that sets ``enrich_on_login`` because its tokens carry no groups (Google Workspace). ``enrich_on_login`` outside api mode is ignored, so a manual provider never reaches the directory.
    """
    enrich_requested = provider.groups.enrich_on_login and provider.groups.mode == "api"
    return (identity.groups_overflowed) or (enrich_requested)


def merge_userinfo_claims(
    *, id_token_claims: dict[str, Any], userinfo_claims: dict[str, Any]
) -> dict[str, Any]:
    """Fill the profile claims the ID token left blank from the userinfo response.

    Only ``email``, ``name`` and ``preferred_username`` are filled, and only where
    the ID token has no non-blank value. An ``email`` filled from userinfo brings
    that response's ``email_verified`` and ``xms_edov`` with it, since each vouches
    only for the address it arrived with. Where both name the same address, userinfo
    fills a proof the ID token lacks. A userinfo response for another subject
    raises UserinfoSubjectMismatchError, because OIDC Core 5.3.4 forbids using it.
    """
    if userinfo_claims.get("sub") != id_token_claims.get("sub"):
        raise UserinfoSubjectMismatchError("userinfo response subject does not match the ID token")
    merged = dict(id_token_claims)
    for claim in _USERINFO_FILL_CLAIMS:
        value = _claim_text(claims=userinfo_claims, name=claim)
        if value and not (_claim_text(claims=id_token_claims, name=claim)):
            merged[claim] = value
    token_email = _claim_text(claims=id_token_claims, name="email")
    info_email = _claim_text(claims=userinfo_claims, name="email")
    same_email = bool(token_email) and ascii_fold(token_email) == ascii_fold(info_email)
    if merged.get("email") != id_token_claims.get("email"):
        for claim in _EMAIL_PROOF_CLAIMS:
            merged.pop(claim, None)
            if claim in userinfo_claims:
                merged[claim] = userinfo_claims[claim]
    elif same_email:
        for claim in _EMAIL_PROOF_CLAIMS:
            if (claim in userinfo_claims) and (claim not in id_token_claims):
                merged[claim] = userinfo_claims[claim]
    return merged


async def fill_from_userinfo_endpoint(
    *, claims: dict[str, Any], client: Any, issuer: str, token: dict[str, Any]
) -> dict[str, Any]:
    """Fill a thin ID token's profile claims from the provider's userinfo endpoint.

    Okta's authorization-code flow is the common case: its ID token carries no
    profile or email claims. Any failure keeps the ID token claims unchanged, so
    the login still completes.
    """
    try:
        metadata = await client.load_server_metadata()
        if not (metadata.get("userinfo_endpoint")):
            return claims
        fetched = await client.userinfo(token=token)
        return merge_userinfo_claims(id_token_claims=claims, userinfo_claims=dict(fetched))
    except Exception as exc:
        failure = describe_http_error(exc)
        logger.warning(
            f"OIDC RP: userinfo claims not used ({_failure_summary(failure)})",
            issuer=issuer,
            operation="userinfo",
            **failure,
        )
        return claims


def _failure_summary(failure: dict[str, object]) -> str:
    """The failure's class and its status or socket reason, for a log line read as plain text.

    Built from :func:`describe_http_error`'s fields, never the exception text, which can
    carry the request URL.
    """
    parts = [str(failure["error_type"])]
    if "status" in failure:
        parts.append(f"HTTP {failure['status']}")
    elif "transport_failure" in failure:
        parts.append(str(failure["transport_failure"]))
    return ", ".join(parts)


_PUBLIC_SAAS_TYPES = frozenset({"google", "entra_id", "okta"})


def provider_tls(provider: OIDCProvider, generic: OutboundTls) -> OutboundTls:
    """Return the TLS posture of the calls to ``provider``.

    Google, Entra and Okta are public SaaS and take ``public-rest``. Any other provider
    takes ``generic``, which carries the operator's exception for it.

    Args:
        provider: The OIDC provider.
        generic: The posture of a provider the engine knows nothing about.
    """
    return PUBLIC_SAAS if provider.type in _PUBLIC_SAAS_TYPES else generic


class OidcRelyingParty:
    """Authlib-backed OIDC relying party over the enabled providers.

    Builds one Authlib ``OAuth`` registry from the ENABLED providers in the
    OIDC provider registry. Each provider registers with client_id/client_secret
    resolved through ``resolve_credential`` (store before env) and an OIDC
    discovery URL, so Authlib validates the id_token against the IdP JWKS on
    callback. Every login sends a PKCE ``S256`` code challenge. Its verifier
    stays in the login session and goes with the code exchange.

    Zero enabled providers is a valid state: the RP holds an empty registry and
    every lookup reports the provider unknown (the router turns that into a 404).

    ``directory_deadline_seconds`` bounds one login's directory group lookup,
    ``auth.oidc_login_directory_deadline_seconds`` in the engine's settings.
    ``tls`` sets the TLS posture of every call to a generic provider: discovery, JWKS,
    token and userinfo. A Google, Entra or Okta provider takes ``public-rest``.
    """

    def __init__(
        self,
        registry: OIDCProviderRegistry,
        *,
        secrets: DfeSecrets | None = None,
        metrics: LoginMetrics | None = None,
        directory_deadline_seconds: float = DEFAULT_DIRECTORY_DEADLINE_SECONDS,
        tls: OutboundTls = OutboundTls(),
    ) -> None:
        self._oauth = OAuth()
        self._secrets = secrets
        self._metrics = metrics if metrics is not None else LoginMetrics()
        self._directory_deadline_seconds = directory_deadline_seconds
        # Only providers we actually registered (enabled + non-empty issuer).
        self._providers: dict[str, OIDCProvider] = {}
        for name, provider in registry.list():
            if not provider.enabled:
                continue
            if not provider.issuer:
                logger.warning("OIDC RP: skipping provider with empty issuer", provider=name)
                continue
            client_id = resolve_credential(
                value=provider.client_id,
                env_name=provider.client_id_env,
                secrets=secrets,
            ).value
            client_secret = resolve_credential(
                secret_path=provider.client_secret_path,
                env_name=provider.client_secret_env,
                secrets=secrets,
            ).value
            self._oauth.register(
                name=name,
                # Authlib treats an unset credential as None, not as an empty string.
                client_id=client_id or None,
                client_secret=client_secret or None,
                server_metadata_url=(
                    f"{provider.issuer.rstrip('/')}/.well-known/openid-configuration"
                ),
                # PKCE: an intercepted authorization code is useless without the session's verifier.
                client_kwargs={
                    "scope": provider.scopes,
                    "code_challenge_method": "S256",
                    "verify": provider_tls(provider, tls).context(connection=provider.issuer),
                },
            )
            self._providers[name] = provider
            logger.info("OIDC RP registered provider", provider=name, issuer=provider.issuer)

    def has_provider(self, provider_name: str) -> bool:
        """True when ``provider_name`` is an enabled, registered provider."""
        return provider_name in self._providers

    def provider_names(self) -> list[str]:
        """Sorted names of the enabled, registered providers."""
        return sorted(self._providers)

    def _client(self, provider_name: str) -> Any:
        """Return the Authlib client for a provider or raise KeyError if unknown."""
        if provider_name not in self._providers:
            raise KeyError(f"OIDC provider '{provider_name}' is not registered or disabled")
        client = self._oauth.create_client(provider_name)
        if client is None:  # pragma: no cover - registry + _providers stay in lockstep
            raise KeyError(f"OIDC provider '{provider_name}' has no Authlib client")
        return client

    async def login_authorization_url(
        self,
        provider_name: str,
        request: Request,
        redirect_uri: str,
        **params: str | int,
    ) -> str:
        """Begin the auth-code flow and return the IdP authorize URL (SPA-friendly).

        Same session state as ``login_redirect`` (state + nonce in
        ``request.session``), but returns the URL for the browser to navigate
        explicitly--``fetch()`` cannot reliably follow a 302 to a cross-origin IdP.
        *params* join the authorize request, such as ``prompt`` and ``max_age``.
        """
        client = self._client(provider_name)
        rv = await client.create_authorization_url(redirect_uri, **params)
        await client.save_authorize_data(request, redirect_uri=redirect_uri, **rv)
        return str(rv["url"])

    async def login_redirect(
        self,
        provider_name: str,
        request: Request,
        redirect_uri: str,
    ) -> Any:
        """Begin the auth-code flow: return Authlib's redirect to the IdP.

        Authlib stashes the OAuth state + nonce in ``request.session`` (hence the
        SessionMiddleware requirement) and returns a 302 to the IdP authorize
        endpoint.
        """
        client = self._client(provider_name)
        return await client.authorize_redirect(request, redirect_uri)

    async def handle_callback(self, provider_name: str, request: Request) -> NormalizedIdentity:
        """Complete the auth-code flow and return the normalized identity.

        ``authorize_access_token`` exchanges the code, then validates the
        id_token signature/nonce/aud/exp against the IdP JWKS. The parsed claims
        arrive under ``token['userinfo']``. We run them through the pure
        ``extract_identity`` to get sub/email/name/groups.
        """
        provider = self._providers[provider_name]  # KeyError if unknown - caller guards
        client = self._client(provider_name)
        metadata = await client.load_server_metadata()
        # Authlib checks aud only through azp unless told, and OIDC Core 3.1.3.7 requires our client_id in aud.
        claims_options = {
            "iss": {"values": [metadata.get("issuer") or provider.issuer]},
            "aud": {"essential": True, "value": client.client_id},
        }
        token = await client.authorize_access_token(request, claims_options=claims_options)
        return await self._identity_from_token(
            client=client, provider=provider, provider_name=provider_name, token=token
        )

    async def _identity_from_token(
        self, *, client: Any, provider: OIDCProvider, provider_name: str, token: dict[str, Any]
    ) -> NormalizedIdentity:
        """The identity a validated token response names, its groups read from the directory where the token carries none."""
        # Authlib parses + validates the id_token and exposes its claims here.
        userinfo = dict(token.get("userinfo") or {})
        if needs_userinfo(claims=userinfo, wants_email_proof=bool(provider.trusted_email_domains)):
            userinfo = await fill_from_userinfo_endpoint(
                claims=userinfo, client=client, issuer=provider.issuer, token=token
            )
        identity = extract_identity(provider, userinfo)
        # Enrich from the directory API in two cases: an Entra >200 overage (the
        # token dropped the groups array), or a provider that never puts groups
        # in the token at all (google-workspace, enrich_on_login).
        if needs_directory_groups(identity=identity, provider=provider):
            identity = await self._enrich_groups_from_directory(
                provider,
                identity,
                userinfo,
                access_token=str(token.get("access_token") or ""),
                provider_name=provider_name,
            )
        return identity

    async def _enrich_groups_from_directory(
        self,
        provider: OIDCProvider,
        identity: NormalizedIdentity,
        userinfo: dict[str, Any],
        *,
        access_token: str = "",
        provider_name: str,
    ) -> NormalizedIdentity:
        """Fetch the user's groups from the provider directory API.

        Runs ONLY after Authlib has validated the id_token, so it never weakens
        token validation. Handles two shapes with one path:
          - Entra >200 overage: the token carried a ``_claim_names`` pointer, not
            the groups. Graph is asked with the user's ``access_token`` first, then
            the app credentials, and the fetched GUIDs resolve to roles by
            ``source_id`` just like a normal (<200) Entra login.
          - Providers with no groups claim (google-workspace): the directory is
            the only source of membership, read with the user's own
            ``access_token`` from this login.

        The directory key is the provider's stable object id where present
        (Entra ``oid``), falling back to email then ``sub`` (Google's lookups
        key a user on their email).

        An answer is authoritative, an empty one included: the user is in no
        directory group, whatever the token claimed. So is a refusal (a 401 or 403,
        a missing scope or credential), which the login judges on no directory
        groups, so a user cannot keep any by declining a consent scope. Only an
        outage keeps the groups the signed ID token carries, counted and logged
        once, so a directory outage never locks a user out. Where the token carries
        none either, the identity is marked ``groups_unresolved`` and the login keeps
        the account's stored groups.

        A lookup still running at ``directory_deadline_seconds`` is cancelled and
        counts as an outage, so a slow refusal keeps the groups the login already has.
        """
        from dfe_engine.auth.oidc.adapters import get_adapter
        from dfe_engine.auth.oidc.adapters.base import LookupFailure, lookup_failure

        directory_id = str(userinfo.get("oid") or identity.email or identity.subject)
        failure: dict[str, Any] = {}
        deadline = asyncio.timeout(self._directory_deadline_seconds)
        started = time.monotonic()
        try:
            adapter = get_adapter(provider, access_token=access_token, secrets=self._secrets)
            async with deadline:
                fetched = await adapter.resolve_user_groups(directory_id)
        except Exception as exc:
            failure = describe_http_error(exc)
            if deadline.expired():
                fetched = LookupFailure.OUTAGE
                failure["deadline_seconds"] = self._directory_deadline_seconds
                failure["elapsed_seconds"] = round(time.monotonic() - started, 3)
            else:
                fetched = lookup_failure(exc)
        if fetched is LookupFailure.OUTAGE:
            unresolved = not identity.groups
            self._metrics.directory_fallback(provider_name)
            logger.warning(
                "OIDC RP: directory could not answer the group lookup, keeping the last known groups",
                operation="resolve_user_groups",
                overflow=identity.groups_overflowed,
                provider=provider.issuer,
                provider_name=provider_name,
                claimed_group_count=len(identity.groups),
                kept="stored_groups" if unresolved else "token_groups",
                **failure,
            )
            return identity.model_copy(update={"groups_unresolved": unresolved})
        if isinstance(fetched, LookupFailure):
            self._metrics.directory_refused(provider_name)
            logger.warning(
                "OIDC RP: directory refused the group lookup, judging the login on no directory groups",
                operation="resolve_user_groups",
                overflow=identity.groups_overflowed,
                provider=provider.issuer,
                provider_name=provider_name,
                claimed_group_count=len(identity.groups),
                **failure,
            )
            return identity.model_copy(update={"groups": []})
        group_ids = [g.id for g in fetched if g.id]
        logger.info(
            "OIDC RP: resolved groups via directory",
            provider=provider.issuer,
            overflow=identity.groups_overflowed,
            group_count=len(group_ids),
        )
        return identity.model_copy(update={"groups": group_ids})


def build_relying_party(
    registry: OIDCProviderRegistry,
    *,
    secrets: DfeSecrets | None = None,
    metrics: LoginMetrics | None = None,
    directory_deadline_seconds: float = DEFAULT_DIRECTORY_DEADLINE_SECONDS,
    tls: OutboundTls = OutboundTls(),
) -> OidcRelyingParty | None:
    """Build an RP over the registry's CURRENT contents, or None if it cannot be built.

    An RP SNAPSHOTS the enabled providers at construction - both its own
    ``_providers`` map and the Authlib client registry underneath it, which
    caches one client per name and will NOT pick up a re-registration. So the RP
    has to be rebuilt wholesale whenever the registry changes. Otherwise the
    login endpoints keep serving the provider set from process start and a
    freshly created provider 404s until a restart. Rebuilding is local work:
    Authlib fetches the discovery document lazily on first use, so nothing here
    touches the network.

    Never raises. RP setup is not allowed to break startup, and one provider
    with malformed config must not take a CRUD write down with it.
    """
    try:
        return OidcRelyingParty(
            registry,
            secrets=secrets,
            metrics=metrics,
            directory_deadline_seconds=directory_deadline_seconds,
            tls=tls,
        )
    except Exception as exc:
        # The text can quote a provider file's values, so the log takes the class and status only.
        logger.warning("OIDC relying party unavailable", **describe_http_error(exc))
        return None
