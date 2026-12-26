"""Tests for the field maps router."""

import pytest
from fastapi.testclient import TestClient

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import get_field_map_registry_optional
from dfe_engine.settings import FieldMapSettings
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.present import present


@pytest.fixture
def app_with_fieldmaps(tmp_path):
    """App fixture with FieldMapRegistry initialized."""
    from dfe_engine.api.app import create_app
    from dfe_engine.api.deps import _registries
    from dfe_engine.settings import (
        APISettings,
        AuthSettings,
        DFESettings,
        FieldMapSettings,
        LocalAuthSettings,
        ServicesSettings,
        SourceSettings,
    )

    fm_dir = tmp_path / "fieldmaps"
    fm_dir.mkdir()

    settings = DFESettings(
        config_dir=str(tmp_path),
        source=SourceSettings(sources_dir=str(tmp_path / "sources")),
        services=ServicesSettings(config_yaml_dir=str(tmp_path / "services")),
        fieldmap=FieldMapSettings(fieldmaps_dir=str(fm_dir)),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(tmp_path / "auth"),
            # Production posture refuses to start on the shipped admin password.
            local=LocalAuthSettings(admin_password="test-admin-pw"),
        ),
        api=APISettings(jwt_secret="test-secret-hmac-key-at-least-32-bytes"),
    )
    for d in ["sources", "services"]:
        (tmp_path / d).mkdir(exist_ok=True)

    app = create_app(settings=settings)
    yield app
    _registries.clear()


@pytest.fixture
def fm_client(app_with_fieldmaps):
    with TestClient(app_with_fieldmaps, raise_server_exceptions=False) as c:
        admin_on_its_own_password(app_with_fieldmaps)
        yield c


@pytest.fixture
def fm_admin_headers(app_with_fieldmaps, fm_client):
    from dfe_engine.settings import APISettings, DFESettings

    settings = DFESettings(api=APISettings(jwt_secret="test-secret-hmac-key-at-least-32-bytes"))
    token = session_token(
        app_with_fieldmaps, settings, {"sub": "admin", "org_id": "test-org", "roles": ["admin"]}
    )
    return {"Authorization": f"Bearer {token}"}


class TestFieldMapsList:
    def test_a_fresh_deployment_lists_the_shipped_maps(self, fm_client, fm_admin_headers):
        resp = fm_client.get("/api/v1/field-maps", headers=fm_admin_headers)
        assert resp.status_code == 200
        listed = {item["standard"] for item in resp.json()["items"]}
        assert {"sigma", "ecs", "cim", "ocsf"} <= listed

    def test_list_requires_auth(self, fm_client):
        resp = fm_client.get("/api/v1/field-maps")
        assert resp.status_code == 401


class TestFieldMapsWrite:
    def test_an_added_standard_is_stored_and_read_back(self, fm_client, fm_admin_headers):
        body = {
            "standard": "acme",
            "mappings": {"who": "user_name", "what": {"json_path": "act.name"}},
        }

        created = fm_client.post("/api/v1/field-maps", json=body, headers=fm_admin_headers)

        assert created.status_code == 201, created.text
        stored = fm_client.get("/api/v1/field-maps/acme", headers=fm_admin_headers).json()
        assert stored["mappings"]["who"] == "user_name"
        assert stored["mappings"]["what"]["json_path"] == "act.name"

    def test_a_target_that_reads_nothing_is_refused(self, fm_client, fm_admin_headers):
        body = {"standard": "acme", "mappings": {"who": {"type": "String"}}}

        resp = fm_client.post("/api/v1/field-maps", json=body, headers=fm_admin_headers)

        assert resp.status_code == 422

    def test_an_operators_map_wins_over_a_shipped_default(self, fm_client, fm_admin_headers):
        url = "/api/v1/field-maps/ecs"
        shipped = fm_client.get(url, headers=fm_admin_headers).json()["mappings"]
        body = {"standard": "ecs", "mappings": {"user.name": "who"}}

        resp = fm_client.post("/api/v1/field-maps", json=body, headers=fm_admin_headers)

        assert resp.status_code == 201, resp.text
        assert fm_client.get(url, headers=fm_admin_headers).json()["mappings"] == {
            "user.name": "who"
        }
        assert shipped != {"user.name": "who"}

    def test_a_bad_key_in_a_hand_edited_map_is_named(self, fm_client, fm_admin_headers, tmp_path):
        path = tmp_path / "fieldmaps" / "acme" / "_default.yaml"
        path.parent.mkdir()
        path.write_text("standard: acme\nmappings:\n  who: {colum: user_name}\n", encoding="utf-8")
        present(present(get_field_map_registry_optional())._store).refresh()

        resp = fm_client.get("/api/v1/field-maps/acme", headers=fm_admin_headers)

        assert resp.status_code == 422, resp.text
        assert "acme/_default.yaml" in resp.text
        assert "colum" in resp.text


class TestFieldMapsNotFound:
    def test_get_missing_standard(self, fm_client, fm_admin_headers):
        resp = fm_client.get("/api/v1/field-maps/nosuch", headers=fm_admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_get_missing_source(self, fm_client, fm_admin_headers):
        resp = fm_client.get("/api/v1/field-maps/sigma/myhost", headers=fm_admin_headers)
        assert resp.status_code == 404

    def test_delete_missing(self, fm_client, fm_admin_headers):
        resp = fm_client.delete("/api/v1/field-maps/sigma/myhost", headers=fm_admin_headers)
        assert resp.status_code == 404


def test_with_no_operator_directory_the_shipped_maps_are_read_only(client, admin_headers):
    listed = client.get("/api/v1/field-maps", headers=admin_headers)
    written = client.post(
        "/api/v1/field-maps",
        json={"standard": "acme", "mappings": {"who": "user_name"}},
        headers=admin_headers,
    )

    assert "ecs" in {item["standard"] for item in listed.json()["items"]}
    assert (written.status_code, written.json()["code"]) == (503, "not_configured")


def test_a_misspelt_default_standard_stops_the_start(api_settings):
    settings = api_settings.model_copy(
        update={"fieldmap": FieldMapSettings(default_standard="ecss")}
    )

    with pytest.raises(ValueError, match=r"'ecss' has no field map\. Known: .*ecs"):
        with TestClient(create_app(settings=settings)):
            pass
