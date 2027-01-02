"""Every error answers RFC 9457 problem+json, through scalo's handlers and the engine's."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dfe_engine.api.errors import ErrorCode
from dfe_engine.gitcrud.commit_policy import NAME_MAX
from dfe_engine.settings import DFESettings, GitopsSettings


class TestExceptionHandlers:
    """Exception -> HTTP response mapping."""

    def test_401_no_auth_header(self, client: TestClient):
        resp = client.get("/api/v1/auth/me")
        assert resp.status_code == 401
        data = resp.json()
        assert data["code"] == "unauthorized"
        assert data["detail"]

    def test_401_bad_token(self, client: TestClient):
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": "Bearer garbage"},
        )
        assert resp.status_code == 401

    def test_403_viewer_write(self, client: TestClient, viewer_headers: dict, sample_source: dict):
        resp = client.post("/api/v1/sources", json=sample_source, headers=viewer_headers)
        assert resp.status_code == 403
        data = resp.json()
        assert data["code"] == "forbidden"

    def test_404_source_not_found(self, client: TestClient, admin_headers: dict):
        resp = client.get("/api/v1/sources/nonexistent", headers=admin_headers)
        assert resp.status_code == 404
        data = resp.json()
        assert data["code"] == "not_found"

    def test_422_pydantic_validation(self, client: TestClient):
        # Missing required 'password' field in login
        resp = client.post("/api/v1/auth/login", json={"username": "admin"})
        assert resp.status_code == 422
        data = resp.json()
        assert data["code"] == "validation_error"
        assert len(data["errors"]) > 0
        assert data["errors"][0]["field"]  # field path present

    def test_error_response_shape_consistent(self, client: TestClient):
        resp = client.get("/api/v1/sources/nonexistent")  # no auth
        assert resp.headers["content-type"] == "application/problem+json"
        assert {"type", "title", "status", "detail", "code"} <= set(resp.json())

    def test_health_no_auth(self, client: TestClient):
        """Health endpoints need no auth. Liveness is dependency-free (always
        200), and readiness is fail-closed on ClickHouse, so it is 200 when CH is
        reachable and 503 when not - both valid, neither an auth 401."""
        resp = client.get("/livez")
        assert resp.status_code == 200, f"/livez returned {resp.status_code}"
        assert "status" in resp.json()

        resp = client.get("/readyz")
        assert resp.status_code in (200, 503), f"/readyz returned {resp.status_code}"
        assert "status" in resp.json()

    def test_retired_health_aliases_are_gone(self, client: TestClient):
        """The old spellings must 404, not answer.

        scalo 2.29.12 retired them. An alias kept alive still answers 200, so a
        chart left probing the old name keeps passing and the migration looks
        finished when it is not - which is how this service's chart probed
        /health/live against a scalo that had stopped serving it. Asserting the
        404 is what makes a re-added alias fail a test instead of hiding.
        """
        for path in ("/health/live", "/health/ready", "/health/startup", "/healthz", "/startupz"):
            resp = client.get(path)
            assert resp.status_code == 404, f"{path} still answers ({resp.status_code})"


class TestTheRouterAnswersAProblem:
    """A path no route matches, or a method its route does not take, answers a problem."""

    def test_an_unknown_path(self, client: TestClient):
        resp = client.get("/api/v1/no-such-route")

        assert resp.status_code == 404
        assert resp.json() == {
            "type": "about:blank",
            "title": "Not Found",
            "status": 404,
            "detail": "Not Found",
        }

    def test_a_method_the_route_does_not_take(self, client: TestClient, admin_headers: dict):
        resp = client.patch("/api/v1/sources", headers=admin_headers)

        assert resp.status_code == 405
        assert resp.json()["title"] == "Method Not Allowed"
        # The router's Allow header survives the problem.
        assert resp.headers["allow"]


class TestServiceUnavailable:
    """scalo ServiceUnavailable (CH resilience budget exhausted) -> 503, never 500."""

    @staticmethod
    def _app():
        from fastapi import FastAPI
        from scalo.resilience import ServiceUnavailable

        from dfe_engine.api.errors import install_exception_handlers

        app = FastAPI()
        install_exception_handlers(app)

        @app.get("/dead")
        def _dead():
            raise ServiceUnavailable("ClickHouse unreachable after 60s (3 attempts)")

        @app.get("/waking")
        def _waking():
            raise ServiceUnavailable("ClickHouse unreachable after 300s", waking=True)

        return app

    def test_budget_exhausted_maps_to_503(self):
        c = TestClient(self._app(), raise_server_exceptions=False)
        resp = c.get("/dead")
        assert resp.status_code == 503
        data = resp.json()
        assert data["code"] == "service_unavailable"
        assert data["waking"] is False
        assert data["detail"]

    def test_waking_says_warming_up(self):
        c = TestClient(self._app(), raise_server_exceptions=False)
        resp = c.get("/waking")
        assert resp.status_code == 503
        data = resp.json()
        assert data["code"] == "service_unavailable"
        assert data["waking"] is True
        assert "warming up" in data["detail"].lower()


class TestAnUnexpectedFailure:
    """The catch-all 500 answers in the shape the caller's client parses."""

    @staticmethod
    def _client() -> TestClient:
        from fastapi import FastAPI

        from dfe_engine.api.errors import install_exception_handlers
        from dfe_engine.api.v1.scim import SCIM_ROOT
        from dfe_engine.gitcrud import ConcurrencyConflictError

        app = FastAPI()
        install_exception_handlers(app)

        @app.get(f"{SCIM_ROOT}/Users/broken")
        def _scim_broken():
            raise RuntimeError("volume went away")

        @app.get("/api/v1/broken")
        def _native_broken():
            raise RuntimeError("volume went away")

        @app.get(f"{SCIM_ROOT}/Users/conflict")
        def _scim_conflict():
            raise ConcurrencyConflictError("accounts", "kaz", {}, "abc")

        return TestClient(app, raise_server_exceptions=False)

    def test_a_scim_route_answers_a_scim_error(self):
        resp = self._client().get("/api/v1/scim/v2/Users/broken")

        assert resp.status_code == 500
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert resp.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
        assert resp.json()["detail"] == "An unexpected error occurred"
        assert "volume went away" not in resp.text

    def test_a_scim_write_that_met_a_changed_deploy_repo_answers_a_scim_409(self):
        resp = self._client().get("/api/v1/scim/v2/Users/conflict")

        assert resp.status_code == 409
        assert resp.headers["content-type"].startswith("application/scim+json")
        assert resp.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
        assert "Send the request again" in resp.json()["detail"]

    def test_a_native_route_answers_a_problem(self):
        resp = self._client().get("/api/v1/broken")

        assert resp.status_code == 500
        assert resp.headers["content-type"] == "application/problem+json"
        assert resp.json()["code"] == ErrorCode.INTERNAL_ERROR
        assert "volume went away" not in resp.text


def _unreadable(kind: str) -> Exception:
    from dfe_engine.auth.accounts import AccountFileError
    from dfe_engine.gitcrud.engine import UnreadableResourceError
    from dfe_engine.yaml_utils import yaml_load_string

    if kind == "account":
        return AccountFileError("private-name.yaml", "ParserError")
    if kind == "resource":
        return UnreadableResourceError("private-name.yaml is not a mapping")
    texts = {"yaml": "password: [private-value", "value": "private: 2026-13-45"}
    try:
        yaml_load_string(texts[kind])
    except Exception as exc:
        return exc
    raise AssertionError("the text loaded")


@pytest.mark.parametrize("kind", ["account", "resource", "yaml", "value"])
@pytest.mark.parametrize("path", ["/api/v1/read", "/api/v1/scim/v2/Users/read"])
def test_an_unreadable_stored_file_answers_a_problem_that_names_no_file(kind: str, path: str):
    from fastapi import FastAPI

    from dfe_engine.api.errors import install_exception_handlers

    app = FastAPI()
    install_exception_handlers(app)

    @app.get(path)
    def _read():
        raise _unreadable(kind)

    resp = TestClient(app, raise_server_exceptions=False).get(path)

    assert "private" not in resp.text
    if "scim" in path:
        assert resp.status_code == 503
        assert resp.headers["content-type"].startswith("application/scim+json")
    else:
        assert resp.status_code == 409
        assert resp.json()["code"] == ErrorCode.FILE_UNREADABLE


def test_a_body_nested_past_the_stack_answers_422():
    import copy
    from typing import Any

    from fastapi import FastAPI

    from dfe_engine.api.errors import install_exception_handlers

    app = FastAPI()
    install_exception_handlers(app)

    @app.post("/api/v1/walk")
    def _walk(body: dict[str, Any]):
        return {"keys": len(copy.deepcopy(body))}

    deep = "1"
    for _ in range(5000):
        deep = '{"k":' + deep + "}"
    resp = TestClient(app, raise_server_exceptions=False).post(
        "/api/v1/walk", content=deep, headers={"content-type": "application/json"}
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == ErrorCode.VALIDATION_ERROR


@pytest.fixture
def on_a_deploy_repo(api_settings: DFESettings) -> DFESettings:
    """The API fixtures' settings on a local deploy repo. Request it ahead of ``client``."""
    api_settings.gitops = GitopsSettings(
        enabled=True, local_path=str(Path(api_settings.config_dir) / "deploy"), push=False
    )
    return api_settings


_RULE = {"name": "r1", "source": "main", "where_clause": "severity = 'high'"}


class TestABadRequestNeverAnswers500:
    """Malformed bodies and names a store cannot hold answer a 4xx problem, never 500."""

    @pytest.mark.parametrize(
        ("authed", "method", "path", "body", "status", "code"),
        [
            # The core-resource guard reads the body before auth runs.
            pytest.param(
                False,
                "POST",
                "/api/v1/field-maps",
                b"[]",
                401,
                "unauthorized",
                id="guard-json-array",
            ),
            pytest.param(
                False,
                "POST",
                "/api/v1/field-maps",
                b"null",
                401,
                "unauthorized",
                id="guard-json-null",
            ),
            pytest.param(
                False,
                "POST",
                "/api/v1/field-maps",
                b'"x"',
                401,
                "unauthorized",
                id="guard-json-string",
            ),
            pytest.param(
                False,
                "DELETE",
                "/api/v1/schemas/definitions/%2e%2e",
                b"",
                401,
                "unauthorized",
                id="guard-dotdot-schema",
            ),
            pytest.param(
                True,
                "GET",
                "/api/v1/schemas/definitions/%2e%2e/export",
                b"",
                422,
                "validation_error",
                id="schema-dotdot",
            ),
            pytest.param(
                True, "GET", "/api/v1/sources/a%20b", b"", 400, "invalid_name", id="source-space"
            ),
            pytest.param(
                True, "GET", "/api/v1/sources/x%00y", b"", 400, "invalid_name", id="source-nul"
            ),
            pytest.param(
                True,
                "GET",
                "/api/v1/sources/" + "a" * (NAME_MAX + 1),
                b"",
                400,
                "invalid_name",
                id="source-too-long",
            ),
            pytest.param(
                True,
                "PUT",
                "/api/v1/helm/files/" + "a" * 300 + "/vars/x",
                b'{"value": 1}',
                400,
                "invalid_name",
                id="helm-file-too-long",
            ),
            pytest.param(
                True,
                "GET",
                "/api/v1/helm/files/no-such-file/vars",
                b"",
                404,
                "not_found",
                id="helm-file-missing",
            ),
            pytest.param(
                True,
                "POST",
                "/api/v1/rules",
                {**_RULE, "severity": "x"},
                422,
                "validation_error",
                id="rule-severity",
            ),
        ],
    )
    def test_refused_as_a_problem(
        self,
        on_a_deploy_repo: DFESettings,
        client: TestClient,
        admin_headers: dict,
        authed: bool,
        method: str,
        path: str,
        body: bytes | dict,
        status: int,
        code: str,
    ):
        headers = {"Content-Type": "application/json", **(admin_headers if authed else {})}
        if isinstance(body, dict):
            resp = client.request(method, path, json=body, headers=headers)
        else:
            resp = client.request(method, path, content=body, headers=headers)

        assert (resp.status_code, resp.json()["code"]) == (status, code), resp.text


@pytest.mark.parametrize("path", ["/api/v1/write", "/api/v1/scim/v2/Users/write"])
def test_a_pushed_review_with_no_pull_request_answers_503(path: str):
    from fastapi import FastAPI

    from dfe_engine.api.errors import install_exception_handlers
    from dfe_engine.gitcrud.forge import ForgeError

    app = FastAPI()
    install_exception_handlers(app)

    @app.post(path)
    def _write():
        raise ForgeError("private-host answered 502", status=502)

    resp = TestClient(app, raise_server_exceptions=False).post(path)

    assert resp.status_code == 503
    assert "private-host" not in resp.text
    assert "review branch" in resp.text
