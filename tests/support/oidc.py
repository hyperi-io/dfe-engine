#  Project:      dfe-engine
#  File:         tests/support/oidc.py
#  Purpose:      Store the provider a stub relying party serves, so its logins are let through
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A login is served only for a provider the registry enables, stub relying party or not."""

from typing import Any

from dfe_engine.auth.oidc.models import OIDCProvider
from dfe_engine.auth.oidc.rp import NormalizedIdentity

# The domains the stub relying parties' test identities carry, so their sign-ins pass the trusted-domain check.
TEST_EMAIL_DOMAINS = ("acme.test", "example.com", "example.test")


def serve_provider(app: Any, name: str = "stub") -> None:
    """Store *name* enabled in the app's provider registry, trusted for the test email domains, as an RP built from it would have found it."""
    app.state.oidc_provider_registry.create(
        name,
        OIDCProvider(
            issuer="https://idp.example",
            trusted_email_domains=list(TEST_EMAIL_DOMAINS),
            type="generic",
        ),
    )


class ManyOidcRp:
    """An RP stub that answers each provider's callback with the identity the test gives it."""

    def __init__(self) -> None:
        """Start with no provider signing anyone in."""
        self.identities: dict[str, NormalizedIdentity] = {}

    def has_provider(self, name: str) -> bool:
        """Serve the providers the test has given an identity."""
        return name in self.identities

    async def handle_callback(self, provider: str, request: object) -> NormalizedIdentity:
        """Answer with *provider*'s current identity."""
        return self.identities[provider]
