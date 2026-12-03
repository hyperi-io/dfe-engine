#  Project:      dfe-engine
#  File:         src/dfe_engine/auth/oidc/session.py
#  Purpose:      Session cookie middleware signed with HMAC-SHA384
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The OIDC relying-party's session cookie, signed with HMAC-SHA384.

Starlette's ``SessionMiddleware`` signs with itsdangerous's default, HMAC-SHA1,
and takes no digest argument. The cookie carries the OAuth state and nonce, and
the DFE hash standard is SHA-384.
"""

import hashlib
from typing import Any

import itsdangerous
from starlette.datastructures import Secret
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp


class Sha384SessionMiddleware(SessionMiddleware):
    """``SessionMiddleware`` whose cookie signature is HMAC-SHA384."""

    def __init__(self, app: ASGIApp, secret_key: str | Secret, **kwargs: Any) -> None:
        super().__init__(app, secret_key=secret_key, **kwargs)
        # Read by SessionMiddleware's request handling, so vulture sees no reader.
        self.signer = itsdangerous.TimestampSigner(  # noqa: V101
            str(secret_key), digest_method=hashlib.sha384
        )
