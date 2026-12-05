#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_oidc/test_session.py
#  Purpose:      Tests for the HMAC-SHA384 session cookie middleware
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import base64
import hashlib
import json

import itsdangerous
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from dfe_engine.auth.oidc.session import Sha384SessionMiddleware

SECRET = "session-test-secret-of-at-least-32-bytes"


def _app() -> Starlette:
    async def store(request: Request) -> JSONResponse:
        request.session["state"] = "abc"
        return JSONResponse({})

    async def read(request: Request) -> JSONResponse:
        return JSONResponse({"state": request.session.get("state")})

    return Starlette(
        routes=[Route("/store", store), Route("/read", read)],
        middleware=[Middleware(Sha384SessionMiddleware, secret_key=SECRET)],
    )


def _cookie_signed_with(digest: object) -> str:
    payload = base64.b64encode(json.dumps({"state": "forged"}).encode())
    signer = itsdangerous.TimestampSigner(SECRET, digest_method=digest)
    return signer.sign(payload).decode()


def test_cookie_round_trips_and_is_signed_with_sha384() -> None:
    client = TestClient(_app())
    client.get("/store")
    cookie = client.cookies["session"]
    signer = itsdangerous.TimestampSigner(SECRET, digest_method=hashlib.sha384)
    signer.unsign(cookie)  # raises BadSignature if the digest is not SHA-384
    assert client.get("/read").json() == {"state": "abc"}


def test_a_sha1_signed_cookie_is_rejected() -> None:
    client = TestClient(_app(), cookies={"session": _cookie_signed_with(hashlib.sha1)})
    assert client.get("/read").json() == {"state": None}


def test_a_sha384_signed_cookie_is_accepted() -> None:
    client = TestClient(_app(), cookies={"session": _cookie_signed_with(hashlib.sha384)})
    assert client.get("/read").json() == {"state": "forged"}
