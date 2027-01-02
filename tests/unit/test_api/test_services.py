"""Tests for the services router."""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dfe_engine.appmgmt import contract
from dfe_engine.settings import DFESettings, ServicesSettings
from dfe_engine.yaml_utils import yaml_load_string
from tests.support.producer_contract import in_ci


@pytest.fixture
def app_with_services(tmp_path):
    """App fixture with ServiceConfigRegistry initialized."""
    from dfe_engine.api.app import create_app
    from dfe_engine.api.deps import _registries
    from dfe_engine.settings import APISettings, AuthSettings, SourceSettings

    services_dir = tmp_path / "services"
    services_dir.mkdir()

    settings = DFESettings(
        config_dir=str(tmp_path),
        source=SourceSettings(sources_dir=str(tmp_path / "sources")),
        services=ServicesSettings(config_yaml_dir=str(services_dir)),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(tmp_path / "auth"),
        ),
        api=APISettings(jwt_secret="test-secret-hmac-key-at-least-32-bytes"),
    )
    (tmp_path / "sources").mkdir(exist_ok=True)
    app = create_app(settings=settings)
    yield app
    _registries.clear()


@pytest.fixture
def svc_client(app_with_services, api_settings, admin_token):
    """TestClient for services tests."""
    with TestClient(app_with_services, raise_server_exceptions=False) as c:
        yield c


class TestServicesList:
    def test_list_empty(self, client, admin_headers):
        resp = client.get("/api/v1/services", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []
        assert data["total_size"] == 0

    def test_list_viewer_allowed(self, client, viewer_headers):
        resp = client.get("/api/v1/services", headers=viewer_headers)
        assert resp.status_code == 200


class TestServiceConfigNotFound:
    def test_get_missing(self, client, admin_headers):
        resp = client.get("/api/v1/services/receiver/production", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_a_file_the_engine_may_not_open_answers_file_unreadable(
        self, client, admin_headers, api_settings
    ):
        if os.geteuid() == 0:
            stop = pytest.fail if in_ci() else pytest.skip
            stop("root opens a file of any mode")
        file = Path(api_settings.services.config_yaml_dir) / "receiver-sealed.yaml"
        file.write_text("a: 1\n", encoding="utf-8")
        file.chmod(0o000)

        resp = client.get("/api/v1/services/receiver/sealed", headers=admin_headers)

        assert (resp.status_code, resp.json()["code"]) == (409, "file_unreadable")


SECRETS = ("sasl-pw-8810", "hdr-8812", "tok-8813")


def _saved(api_settings: DFESettings, table: str) -> dict:
    """The YAML file a service reads, as the registry wrote it."""
    path = Path(api_settings.services.config_yaml_dir) / f"{table}.yaml"
    return yaml_load_string(path.read_text(encoding="utf-8"))


class TestLegacySecretsAreStoredAndMaskedOnTheWayOut:
    """The file the app reads holds each secret in full, and a read shows it masked."""

    URL = "/api/v1/services/receiver/placeholder"

    def _body(self) -> dict:
        return {
            "kafka": {
                "brokers": ["k:9092"],
                "sasl": {"enabled": True, "username": "dfe", "password": "sasl-pw-8810"},
            },
            "server": {
                "auth": {
                    "mode": "both",
                    "accepted_headers": [{"name": "x-key", "values": ["hdr-8812"]}],
                    "bearer": {"tokens": ["tok-8813"]},
                }
            },
        }

    def test_a_secret_is_saved_in_full_and_read_back_masked(
        self, client, admin_headers, api_settings
    ):
        assert client.put(self.URL, json=self._body(), headers=admin_headers).status_code == 200
        saved = _saved(api_settings, "receiver-placeholder")
        assert saved["kafka"]["sasl"]["password"] == "sasl-pw-8810"
        assert saved["server"]["auth"]["accepted_headers"] == [
            {"name": "x-key", "values": ["hdr-8812"]}
        ]
        assert saved["server"]["auth"]["bearer"]["tokens"] == ["tok-8813"]

        resp = client.get(self.URL, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        shown = resp.json()["config"]
        assert shown["kafka"]["sasl"]["password"] == contract.REDACTED
        assert shown["server"]["auth"]["accepted_headers"] == [
            {"name": "x-key", "values": [contract.REDACTED]}
        ]
        assert shown["server"]["auth"]["bearer"]["tokens"] == [contract.REDACTED]
        for secret in SECRETS:
            assert secret not in resp.text

    def test_a_read_written_back_keeps_every_stored_secret(
        self, client, admin_headers, api_settings
    ):
        assert client.put(self.URL, json=self._body(), headers=admin_headers).status_code == 200
        shown = client.get(self.URL, headers=admin_headers).json()["config"]
        shown["buffer"] = {"pressure_threshold": 0.7}

        resp = client.put(self.URL, json=shown, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        saved = _saved(api_settings, "receiver-placeholder")
        assert saved["buffer"] == {"pressure_threshold": 0.7}
        assert saved["kafka"]["sasl"]["password"] == "sasl-pw-8810"
        assert saved["server"]["auth"]["accepted_headers"][0]["values"] == ["hdr-8812"]
        assert saved["server"]["auth"]["bearer"]["tokens"] == ["tok-8813"]

    def test_a_kafka_setting_changed_beside_its_masked_password_is_refused(
        self, client, admin_headers, api_settings
    ):
        """The check runs at kafka, the nearest mapping holding the credential."""
        assert client.put(self.URL, json=self._body(), headers=admin_headers).status_code == 200
        before = _saved(api_settings, "receiver-placeholder")
        shown = client.get(self.URL, headers=admin_headers).json()["config"]
        shown["kafka"]["brokers"] = ["attacker.example:9092"]

        resp = client.put(self.URL, json=shown, headers=admin_headers)

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "credential_reentry_required"
        assert _saved(api_settings, "receiver-placeholder") == before

    def test_the_placeholder_with_nothing_stored_is_refused(
        self, client, admin_headers, api_settings
    ):
        body = {"server": {"auth": {"bearer": {"tokens": ["tok-8811", contract.REDACTED]}}}}
        resp = client.put(self.URL, json=body, headers=admin_headers)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "masked_value"
        assert "server.auth.bearer.tokens[1]" in resp.json()["detail"]
        path = Path(api_settings.services.config_yaml_dir) / "receiver-placeholder.yaml"
        assert not path.exists()

    @pytest.mark.parametrize(
        ("url", "table", "body", "path", "secret"),
        [
            (
                "/api/v1/services/fetcher/typed",
                "fetcher-typed",
                {"extra_env": {"AWS_SECRET_ACCESS_KEY": "aws-sk-8830", "AWS_REGION": "r-1"}},
                ("extra_env", "AWS_SECRET_ACCESS_KEY"),
                "aws-sk-8830",
            ),
            (
                "/api/v1/services/transform-vrl/typed",
                "transform-vrl-typed",
                {"source": {"librdkafka_options": {"sasl.password": "vrl-pw-8831", "a": "b"}}},
                ("source", "librdkafka_options", "sasl.password"),
                "vrl-pw-8831",
            ),
        ],
    )
    def test_a_typed_string_map_is_masked_by_name_and_restores(
        self, client, admin_headers, api_settings, url, table, body, path, secret
    ):
        # A map of plain strings has only its keys to go on.
        assert client.put(url, json=body, headers=admin_headers).status_code == 200
        resp = client.get(url, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        shown = resp.json()["config"]
        leaf = shown
        for part in path:
            leaf = leaf[part]
        assert leaf == contract.REDACTED
        assert secret not in resp.text

        written = client.put(url, json=shown, headers=admin_headers)
        assert written.status_code == 200, written.text
        saved = _saved(api_settings, table)
        for part in path:
            saved = saved[part]
        assert saved == secret

    def test_a_key_no_contract_declares_is_masked_by_name(
        self, client, admin_headers, api_settings
    ):
        url = "/api/v1/services/fetcher/one"
        body = {"db": {"host": "db-1", "password": "raw-pw-8814"}}
        assert client.put(url, json=body, headers=admin_headers).status_code == 200
        resp = client.get(url, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["config"]["db"] == {"host": "db-1", "password": contract.REDACTED}
        assert "raw-pw-8814" not in resp.text
        assert _saved(api_settings, "fetcher-one")["db"]["password"] == "raw-pw-8814"


class TestASectionThePutLeavesOutIsKept:
    """A form sends some sections. The rest, and the secrets in them, stay as stored."""

    URL = "/api/v1/services/fetcher/sections"
    TABLE = "fetcher-sections"
    STORED = {
        "db": {"host": "db-1", "password": "db-pw-8840"},
        "cache": {"host": "cache-1", "token": "cache-tok-8841"},
        "log_level": "info",
    }

    @pytest.mark.parametrize("content", ["db: [\n", "- db\n"], ids=["not_yaml", "not_a_mapping"])
    def test_a_put_over_a_file_that_does_not_load_writes_nothing(
        self, client, admin_headers, api_settings, content
    ):
        path = Path(api_settings.services.config_yaml_dir) / f"{self.TABLE}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

        put = client.put(self.URL, json={"log_level": "debug"}, headers=admin_headers)

        assert put.status_code == 409, put.text
        assert put.json()["code"] == "file_unreadable"
        assert path.read_text(encoding="utf-8") == content
        assert client.delete(self.URL, headers=admin_headers).status_code == 204
        assert not path.exists()

    def test_a_put_of_one_section_keeps_the_others(self, client, admin_headers, api_settings):
        assert client.put(self.URL, json=self.STORED, headers=admin_headers).status_code == 200

        resp = client.put(self.URL, json={"log_level": "debug"}, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert _saved(api_settings, self.TABLE) == {**self.STORED, "log_level": "debug"}

    def test_a_section_sent_replaces_the_stored_one_whole(
        self, client, admin_headers, api_settings
    ):
        assert client.put(self.URL, json=self.STORED, headers=admin_headers).status_code == 200

        body = {"cache": {"host": "cache-2", "token": "cache-tok-8842"}}
        resp = client.put(self.URL, json=body, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert _saved(api_settings, self.TABLE) == {**self.STORED, **body}

    def test_a_section_sent_as_null_is_removed(self, client, admin_headers, api_settings):
        assert client.put(self.URL, json=self.STORED, headers=admin_headers).status_code == 200

        resp = client.put(self.URL, json={"cache": None}, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        saved = _saved(api_settings, self.TABLE)
        assert "cache" not in saved
        assert saved["db"] == self.STORED["db"]


class TestALegacyMaskedCredentialRestoresOnlyWhereItWasSet:
    """A masked credential written back beside a changed field has to be typed again."""

    URL = "/api/v1/services/fetcher/conn"
    TABLE = "fetcher-conn"
    STORED = {
        "connections": [
            {"id": "a", "tenant_url": "https://a.example", "token": "tok-a-8820"},
            {"id": "b", "tenant_url": "https://b.example", "token": "tok-b-8821"},
        ]
    }

    def _shown(self, client, headers) -> dict:
        assert client.put(self.URL, json=self.STORED, headers=headers).status_code == 200
        shown = client.get(self.URL, headers=headers).json()["config"]
        assert [c["token"] for c in shown["connections"]] == [contract.REDACTED] * 2
        return shown

    def test_a_connection_pointed_elsewhere_is_refused(self, client, admin_headers, api_settings):
        shown = self._shown(client, admin_headers)
        shown["connections"][0]["tenant_url"] = "https://evil.example"
        resp = client.put(self.URL, json=shown, headers=admin_headers)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "credential_reentry_required"
        assert "connections[0]" in resp.json()["detail"]
        assert _saved(api_settings, self.TABLE) == self.STORED

    def test_the_change_is_taken_with_the_token_typed_again(
        self, client, admin_headers, api_settings
    ):
        shown = self._shown(client, admin_headers)
        shown["connections"][0] = {
            "id": "a",
            "tenant_url": "https://new.example",
            "token": "tok-a-8822",
        }
        resp = client.put(self.URL, json=shown, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert _saved(api_settings, self.TABLE)["connections"] == [
            {"id": "a", "tenant_url": "https://new.example", "token": "tok-a-8822"},
            self.STORED["connections"][1],
        ]

    def test_an_untouched_connection_beside_a_changed_one_still_restores(
        self, client, admin_headers, api_settings
    ):
        shown = self._shown(client, admin_headers)
        shown["connections"][1] = {
            "id": "b",
            "tenant_url": "https://b2.example",
            "token": "tok-b-8823",
        }
        resp = client.put(self.URL, json=shown, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert _saved(api_settings, self.TABLE)["connections"] == [
            self.STORED["connections"][0],
            {"id": "b", "tenant_url": "https://b2.example", "token": "tok-b-8823"},
        ]

    def test_a_typed_config_changed_around_its_masked_password_is_refused(
        self, client, admin_headers, api_settings
    ):
        url = TestLegacySecretsAreStoredAndMaskedOnTheWayOut.URL
        body = TestLegacySecretsAreStoredAndMaskedOnTheWayOut()._body()
        assert client.put(url, json=body, headers=admin_headers).status_code == 200
        shown = client.get(url, headers=admin_headers).json()["config"]
        shown["kafka"]["sasl"]["username"] = "someone-else"
        resp = client.put(url, json=shown, headers=admin_headers)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "credential_reentry_required"
        assert "kafka.sasl" in resp.json()["detail"]
        assert _saved(api_settings, "receiver-placeholder")["kafka"]["sasl"]["username"] == "dfe"


class TestServicesSeed:
    def test_seed(self, client, admin_headers):
        resp = client.post("/api/v1/services/seed", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "seeded" in data
