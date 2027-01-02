"""Tests for the alerts router -- alert destination CRUD."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from scalo.secrets import SecretsError

from dfe_engine.api.deps import _registries
from dfe_engine.api.v1 import alerts as alerts_module
from dfe_engine.appmgmt.contract import REDACTED
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.hunts.alert import (
    AlertDestination,
    AlertDestinationRegistry,
    destination_secret_path,
)
from dfe_engine.hunts.hunt_config_registry import alert_destination_names_from_config
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import HuntsSettings, SecretsSettings
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.held_callers import caller_in_group, define_role


def _session_headers(app, sub: str) -> dict[str, str]:
    """Headers for a session of *sub*, made an account with no groups if it has none."""
    if app.state.account_store.get(sub) is None:
        app.state.account_store.create(sub, f"{sub}-pw-4901")
    token = session_token(app, app.state.settings, {"sub": sub, "org_id": "test-org"})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def app_with_alerts(tmp_path):
    """App fixture with alert destinations store initialized."""
    from dfe_engine.api.app import create_app
    from dfe_engine.api.deps import _registries
    from dfe_engine.settings import (
        APISettings,
        AuthSettings,
        DFESettings,
        HuntsSettings,
        SecretsSettings,
        ServicesSettings,
        SourceSettings,
    )

    alert_dir = tmp_path / "alert-destinations"
    alert_dir.mkdir()
    hunts_dir = tmp_path / "hunts"
    hunts_dir.mkdir()

    settings = DFESettings(
        env="test",
        config_dir=str(tmp_path),
        source=SourceSettings(sources_dir=str(tmp_path / "sources")),
        services=ServicesSettings(config_yaml_dir=str(tmp_path / "services")),
        hunts=HuntsSettings(
            alert_destinations_dir=str(alert_dir),
            hunt_dir=str(hunts_dir),
        ),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(tmp_path / "auth"),
        ),
        secrets=SecretsSettings(provider="file", path=str(tmp_path / "secrets")),
        api=APISettings(jwt_secret="test-secret-hmac-key-at-least-32-bytes"),
    )
    for d in ["sources", "services"]:
        (tmp_path / d).mkdir(exist_ok=True)

    app = create_app(settings=settings)
    yield app
    _registries.clear()


@pytest.fixture
def alert_client(app_with_alerts):
    with TestClient(app_with_alerts, raise_server_exceptions=False) as c:
        admin_on_its_own_password(app_with_alerts)
        yield c


@pytest.fixture
def alert_admin_headers(app_with_alerts, alert_client):
    return _session_headers(app_with_alerts, "admin")


@pytest.fixture
def sample_destination():
    return {
        "name": "slack-alerts",
        "url": "slack://T00000000/B00000000/X0000000000000000000000/",
        "description": "Slack channel for DFE alerts",
        "enabled": True,
    }


class TestAlertDestinationsBootstrap:
    def test_bootstrap_creates_missing_directory(self, tmp_path):
        from dfe_engine.api.deps import _registries, bootstrap_registries, shutdown_registries
        from dfe_engine.settings import DFESettings, SecretsSettings

        dest_dir = tmp_path / "config" / "alert-destinations"
        assert not dest_dir.exists()
        settings = DFESettings(
            env="test",
            hunts=HuntsSettings(alert_destinations_dir=str(dest_dir)),
            secrets=SecretsSettings(provider="file", path=str(tmp_path / "secrets")),
        )
        try:
            bootstrap_registries(settings)
            assert dest_dir.is_dir()
            assert "alert_destinations" in _registries
        finally:
            shutdown_registries()

    def test_the_runner_resolves_an_api_created_destination_without_the_engine_directory(
        self, alert_admin_headers, alert_client, sample_destination, app_with_alerts
    ):
        """The runner shares only the secrets backend with the engine, never its volume."""
        from dfe_engine.hunts.runner_cli import _match_notifier

        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 201

        runner_settings = SimpleNamespace(
            hunts=HuntsSettings(), secrets=app_with_alerts.state.settings.secrets
        )
        notifier = _match_notifier(runner_settings)  # ty: ignore[invalid-argument-type]  # only .hunts and .secrets are read

        assert notifier._registry is not None
        assert notifier._registry.resolve("slack-alerts") == sample_destination["url"]

    def test_the_url_is_kept_in_the_secrets_backend_and_never_in_the_engine_directory(
        self, alert_admin_headers, alert_client, sample_destination, tmp_path
    ):
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 201

        url = sample_destination["url"]
        on_disk = [p for p in (tmp_path / "alert-destinations").rglob("*") if p.is_file()]
        assert on_disk, "the destination's description and owner stay in the engine directory"
        assert [p.name for p in on_disk if url in p.read_text(encoding="utf-8")] == []
        stored = tmp_path / "secrets" / "alert-destinations" / "slack-alerts"
        assert url in stored.read_text(encoding="utf-8")


class TestAlertDestinationsList:
    def test_list_empty(self, alert_client, alert_admin_headers):
        resp = alert_client.get("/api/v1/alerts/destinations", headers=alert_admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []
        assert data["total_size"] == 0

    def test_list_requires_auth(self, alert_client):
        resp = alert_client.get("/api/v1/alerts/destinations")
        assert resp.status_code == 401

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            pytest.param("GET", "/api/v1/alerts/destinations", id="list"),
            pytest.param("GET", "/api/v1/alerts/destinations/slack-alerts", id="get"),
            pytest.param("POST", "/api/v1/alerts/destinations", id="create-exists-check"),
            pytest.param("PUT", "/api/v1/alerts/destinations/slack-alerts", id="update"),
        ],
    )
    def test_a_read_the_secrets_backend_refuses_answers_503_without_its_text(
        self, alert_client, alert_admin_headers, sample_destination, tmp_path, method, path
    ):
        """A directory where the secret file stood fails inside the real file provider."""
        created = alert_client.post(
            "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
        )
        assert created.status_code == 201
        stored = tmp_path / "secrets" / "alert-destinations" / "slack-alerts"
        stored.unlink()
        stored.mkdir()

        body = sample_destination if method in ("POST", "PUT") else None
        resp = alert_client.request(method, path, json=body, headers=alert_admin_headers)

        assert resp.status_code == 503, resp.text
        assert resp.json()["code"] == "secrets_unavailable"
        assert str(tmp_path) not in resp.text
        assert "alert-destinations" not in resp.text


class TestAlertDestinationsCRUD:
    def test_create_with_hunt_name_links_hunt(
        self, alert_client, alert_admin_headers, sample_destination
    ):
        from dfe_engine.api.deps import _registries

        hunt_registry = _registries["hunt_configs"]
        hunt_registry.save(
            "owned_hunt",
            {
                "display_name": "Owned",
                "cron": "* * * * *",
                "log_buffer": 60,
                "global_target_table_name": "logs_alerts",
                "customers": ["org_a"],
                "rules": [{"rule_name": "r1"}],
            },
        )

        payload = {**sample_destination, "hunt_name": "owned_hunt"}
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=payload,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 201
        assert resp.json()["hunt_name"] == "owned_hunt"

        hunt = hunt_registry.get("owned_hunt")
        assert "slack-alerts" in hunt["alerts"]["destinations"]

        filtered = alert_client.get(
            "/api/v1/alerts/destinations",
            params={"hunt": "owned_hunt"},
            headers=alert_admin_headers,
        )
        assert filtered.json()["total_size"] == 1

        assert (
            alert_client.delete("/api/v1/hunts/owned_hunt", headers=alert_admin_headers).status_code
            == 204
        )

    def test_editing_a_linked_hunt_keeps_its_alert_destinations(
        self, app_with_alerts, alert_client, alert_admin_headers, sample_destination
    ):
        from dfe_engine.api.deps import _registries

        app_with_alerts.state.org_registry.create("org_a", org_ids=["org_a"])
        hunt_registry = _registries["hunt_configs"]
        hunt_registry.save(
            "owned_hunt",
            {
                "display_name": "Owned",
                "cron": "* * * * *",
                "global_target_table_name": "logs_alerts",
                "customers": ["org_a"],
                "rules": [{"rule_name": "r1"}],
            },
        )
        linked = alert_client.post(
            "/api/v1/alerts/destinations",
            json={**sample_destination, "hunt_name": "owned_hunt"},
            headers=alert_admin_headers,
        )
        assert linked.status_code == 201

        edited = alert_client.put(
            "/api/v1/hunts/owned_hunt",
            json={
                "display_name": "Owned",
                "cron": "*/5 * * * *",
                "global_source_table_name": "dfe.main",
                "global_target_table_name": "logs_alerts",
                "customers": ["org_a"],
                "rules": ["r1"],
                "enabled": False,
            },
            headers=alert_admin_headers,
        )

        assert edited.status_code == 200, edited.text
        stored = hunt_registry.get("owned_hunt")
        assert stored["cron"] == "*/5 * * * *"
        assert stored["alerts"]["destinations"] == ["slack-alerts"]

    @pytest.mark.parametrize(
        ("write", "customers", "status"),
        [
            pytest.param("delete", ["acme"], 204, id="delete-own"),
            pytest.param("delete", ["globex"], 403, id="delete-another"),
            pytest.param("delete", ["acme", "globex"], 403, id="delete-shared"),
            pytest.param("put", ["acme"], 200, id="change-own"),
            pytest.param("put", ["globex"], 403, id="change-another"),
            pytest.param("link", ["acme"], 201, id="link-own"),
            pytest.param("link", ["globex"], 403, id="link-another"),
            pytest.param("link-stored", ["acme"], 204, id="link-stored-own"),
            pytest.param("link-stored", ["acme", "globex"], 403, id="link-stored-shared"),
            pytest.param("link-used", ["acme"], 403, id="link-used-by-another"),
            pytest.param("link-used-dry", ["acme"], 403, id="link-used-by-another-dry-run"),
            pytest.param("link-owned", ["acme"], 403, id="link-owned-by-another"),
            pytest.param("unlink", ["acme"], 204, id="unlink-own"),
            pytest.param("unlink", ["globex"], 403, id="unlink-another"),
        ],
    )
    def test_a_caller_held_to_an_org_never_touches_another_orgs_hunt(
        self,
        app_with_alerts,
        alert_client,
        alert_admin_headers,
        sample_destination,
        audit_events,
        write,
        customers,
        status,
    ):
        from dfe_engine.api.deps import _registries

        for org in ("acme", "globex"):
            app_with_alerts.state.org_registry.create(org, org_ids=[f"{org}-1"])
        define_role(app_with_alerts, "alert_editor", ["alert:*", "hunt:*"], scoped=True)
        held = caller_in_group(
            app_with_alerts,
            app_with_alerts.state.settings,
            "editor",
            roles=["alert_editor"],
            org_ids=["acme"],
        )
        hunts = _registries["hunt_configs"]
        named = [] if write.startswith("link") else ["slack-alerts"]
        hunts.save(
            "their_hunt",
            {
                "cron": "* * * * *",
                "customers": customers,
                "rules": [{"rule_name": "r1"}],
                "alerts": {"destinations": named},
            },
        )
        url = "/api/v1/alerts/destinations/slack-alerts"
        if write != "link":
            made = alert_client.post(
                "/api/v1/alerts/destinations",
                json=sample_destination,
                headers=alert_admin_headers,
            )
            assert made.status_code == 201, made.text
        if write.startswith("link-used"):
            other = hunts.get("their_hunt") | {"customers": ["globex"]}
            hunts.save("globex_hunt", other | {"alerts": {"destinations": ["slack-alerts"]}})
        if write == "link-owned":
            hunts.save("globex_hunt", hunts.get("their_hunt") | {"customers": ["globex"]})
            store = _registries["alert_destinations"]
            store.add(store.get("slack-alerts").model_copy(update={"hunt_name": "globex_hunt"}))

        if write == "delete":
            resp = held.delete(url)
        elif write == "put":
            resp = held.put(url, json={**sample_destination, "enabled": False})
        elif write.startswith("link-"):
            dry = {"dry_run": "true"} if write.endswith("dry") else {}
            resp = held.put("/api/v1/hunts/their_hunt/alert-destinations/slack-alerts", params=dry)
        elif write == "unlink":
            resp = held.delete("/api/v1/hunts/their_hunt/alert-destinations/slack-alerts")
        else:
            resp = held.post(
                "/api/v1/alerts/destinations",
                json={**sample_destination, "hunt_name": "their_hunt"},
            )

        assert resp.status_code == status, resp.text
        stored = alert_client.get(url, headers=alert_admin_headers)
        linked = hunts.get("their_hunt")["alerts"]["destinations"]
        if status == 403:
            assert resp.json()["code"] == "org_not_granted"
            assert "globex" not in resp.json()["detail"]
            if write not in {"link-stored", "unlink"}:
                assert "their_hunt" not in resp.json()["detail"]
            assert linked == named
            if write != "link":
                assert stored.json()["enabled"] is True
            else:
                assert stored.status_code == 404
        elif write == "delete":
            assert stored.status_code == 404
            assert linked == []
        elif write == "unlink":
            assert stored.status_code == 200
            assert linked == []
        else:
            assert linked == ["slack-alerts"]

    @pytest.mark.parametrize("write", ["put", "delete"])
    def test_a_hunt_that_does_not_load_holds_a_destination_for_everyone_but_an_operator(
        self,
        app_with_alerts,
        alert_client,
        alert_admin_headers,
        sample_destination,
        tmp_path,
        write,
    ):
        app_with_alerts.state.org_registry.create("acme", org_ids=["acme-1"])
        define_role(app_with_alerts, "alert_editor", ["alert:*"], scoped=True)
        held = caller_in_group(
            app_with_alerts,
            app_with_alerts.state.settings,
            "editor",
            roles=["alert_editor"],
            org_ids=["acme"],
        )
        url = "/api/v1/alerts/destinations/slack-alerts"
        made = alert_client.post(
            "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
        )
        assert made.status_code == 201, made.text
        (tmp_path / "hunts" / "broken_hunt.yaml").write_text("alerts: [\n", encoding="utf-8")
        body = None if write == "delete" else {**sample_destination, "enabled": False}

        refused = held.request(write, url, json=body)
        allowed = alert_client.request(write, url, headers=alert_admin_headers, json=body)

        assert (refused.status_code, refused.json()["code"]) == (403, "org_not_granted")
        assert "broken_hunt" not in refused.json()["detail"]
        assert allowed.status_code == (204 if write == "delete" else 200), allowed.text

    @pytest.mark.parametrize("fault", ["damaged", "gone"])
    def test_a_destination_whose_secret_does_not_read_is_unlinked_and_removed(
        self, app_with_alerts, alert_client, alert_admin_headers, tmp_path, fault
    ):
        from dfe_engine.api.deps import _registries

        secrets = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
        destinations = AlertDestinationRegistry(
            secrets=secrets, directory=str(tmp_path / "alert-destinations")
        )
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://a/b/c"))
        hunts = _registries["hunt_configs"]
        hunts.save(
            "a_hunt",
            {
                "cron": "* * * * *",
                "customers": ["acme"],
                "rules": [{"rule_name": "r1"}],
                "alerts": {"destinations": ["oncall"]},
            },
        )
        path = destination_secret_path("oncall")
        if fault == "damaged":
            secrets.put(path, "not a destination")
        else:
            secrets.delete(path)
        url = "/api/v1/alerts/destinations/oncall"

        assert alert_client.delete(url, headers=alert_admin_headers).status_code == 204
        assert hunts.get("a_hunt")["alerts"]["destinations"] == []
        assert "oncall" not in destinations
        assert alert_client.delete(url, headers=alert_admin_headers).status_code == 404

    def test_a_damaged_secret_leaves_the_other_destinations_listed(
        self, alert_client, alert_admin_headers, tmp_path
    ):
        from dfe_engine.api.deps import _registries

        secrets = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
        destinations = AlertDestinationRegistry(
            secrets=secrets, directory=str(tmp_path / "alert-destinations")
        )
        _registries["alert_destinations"] = destinations
        for name in ("damaged", "sound"):
            destinations.add(AlertDestination(name=name, url="slack://a/b/c"))
        secrets.put(destination_secret_path("damaged"), "not a destination")

        listed = alert_client.get("/api/v1/alerts/destinations", headers=alert_admin_headers)

        assert listed.status_code == 200, listed.text
        assert [item["name"] for item in listed.json()["items"]] == ["sound"]

    def test_a_delete_the_secrets_backend_turns_down_is_finished_by_a_retry(
        self,
        alert_client,
        alert_admin_headers,
        sample_destination,
        audit_events,
        monkeypatch,
    ):
        from dfe_engine.api.deps import _registries

        made = alert_client.post(
            "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
        )
        assert made.status_code == 201, made.text
        _registries["hunt_configs"].save(
            "a_hunt",
            {
                "cron": "* * * * *",
                "customers": ["acme"],
                "rules": [{"rule_name": "r1"}],
                "alerts": {"destinations": ["slack-alerts"]},
            },
        )
        url = "/api/v1/alerts/destinations/slack-alerts"

        def down(_self, _name):
            raise SecretsError("down")

        with monkeypatch.context() as patch:
            patch.setattr(AlertDestinationRegistry, "remove", down)
            assert alert_client.delete(url, headers=alert_admin_headers).status_code == 503
        (event,) = [e for e in audit_events if e["event"].endswith("alert_destination.unlinked")]
        assert event["details"]["hunts_unlinked"] == ["a_hunt"]
        assert alert_client.delete(url, headers=alert_admin_headers).status_code == 204

    def test_create_with_unknown_hunt_returns_404(
        self, alert_client, alert_admin_headers, sample_destination
    ):
        payload = {**sample_destination, "hunt_name": "no_such_hunt"}
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=payload,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_delete_hunt_deletes_owned_destinations(self, alert_client, alert_admin_headers):
        from dfe_engine.api.deps import _registries

        hunt_registry = _registries["hunt_configs"]
        hunt_registry.save(
            "cascade_hunt",
            {
                "display_name": "Cascade",
                "cron": "* * * * *",
                "log_buffer": 60,
                "global_target_table_name": "logs_alerts",
                "customers": ["org_a"],
                "rules": [{"rule_name": "r1"}],
            },
        )

        dest = {
            "name": "hunt-owned-slack",
            "url": "slack://T00000000/B00000000/X0000000000000000000000/",
            "hunt_name": "cascade_hunt",
        }
        assert (
            alert_client.post(
                "/api/v1/alerts/destinations", json=dest, headers=alert_admin_headers
            ).status_code
            == 201
        )

        assert (
            alert_client.delete(
                "/api/v1/hunts/cascade_hunt", headers=alert_admin_headers
            ).status_code
            == 204
        )

        assert (
            alert_client.get(
                "/api/v1/alerts/destinations/hunt-owned-slack", headers=alert_admin_headers
            ).status_code
            == 404
        )

    def test_a_hunt_delete_lands_when_the_secrets_backend_refuses_the_clean_up(
        self, alert_client, alert_admin_headers, app_with_alerts, tmp_path, audit_events
    ):
        """The mirror cannot be brought into step: the Role does not name its Secret."""
        from dfe_engine.api.deps import _registries
        from dfe_engine.hunts.alert import AlertDestinationRegistry
        from dfe_engine.secrets import build_secrets
        from tests.support.local_kube_api import local_kube_api, mirror_for

        _registries["hunt_configs"].save(
            "refused_hunt",
            {
                "display_name": "Refused",
                "cron": "* * * * *",
                "log_buffer": 60,
                "global_target_table_name": "logs_alerts",
                "customers": ["org_a"],
                "rules": [{"rule_name": "r1"}],
            },
        )
        dest = {"name": "refused-slack", "url": "slack://t", "hunt_name": "refused_hunt"}
        assert (
            alert_client.post(
                "/api/v1/alerts/destinations", json=dest, headers=alert_admin_headers
            ).status_code
            == 201
        )
        token_file = tmp_path / "sa-token"
        token_file.write_text("sa-token-placeholder", encoding="utf-8")
        with local_kube_api("sa-token-placeholder") as kube:
            kube.create_empty("someone-elses-secret")
            settings = app_with_alerts.state.settings
            refusing = AlertDestinationRegistry(
                secrets=build_secrets(settings.secrets),
                directory=settings.hunts.alert_destinations_dir,
                mirror=mirror_for(kube, token_file, name="someone-elses-secret"),
            )
            _registries["alert_destinations"].close()
            _registries["alert_destinations"] = refusing

            resp = alert_client.delete("/api/v1/hunts/refused_hunt", headers=alert_admin_headers)

        assert resp.status_code == 204, resp.text
        (event,) = [e for e in audit_events if e["event"] == "resource.hunt.deleted"]
        assert event["details"]["destinations_left"] == ["refused-slack"]

    def test_delete_hunt_keeps_destination_shared_across_hunts(
        self, alert_client, alert_admin_headers
    ):
        from dfe_engine.api.deps import _registries

        hunt_registry = _registries["hunt_configs"]
        for hunt_name in ("hunt_a", "hunt_b"):
            hunt_registry.save(
                hunt_name,
                {
                    "display_name": hunt_name,
                    "cron": "* * * * *",
                    "log_buffer": 60,
                    "global_target_table_name": "logs_alerts",
                    "customers": ["org_a"],
                    "rules": [{"rule_name": "r1"}],
                    "alerts": {"destinations": ["shared-slack"]},
                },
            )

        dest = {
            "name": "shared-slack",
            "url": "slack://T00000000/B00000000/X0000000000000000000000/",
            "hunt_name": "hunt_a",
        }
        assert (
            alert_client.post(
                "/api/v1/alerts/destinations", json=dest, headers=alert_admin_headers
            ).status_code
            == 201
        )

        assert (
            alert_client.delete("/api/v1/hunts/hunt_a", headers=alert_admin_headers).status_code
            == 204
        )

        assert (
            alert_client.get(
                "/api/v1/alerts/destinations/shared-slack", headers=alert_admin_headers
            ).status_code
            == 200
        )
        assert (
            alert_client.get(
                "/api/v1/alerts/destinations/shared-slack", headers=alert_admin_headers
            )
            .json()
            .get("hunt_name")
            is None
        )

        hunt_registry.delete("hunt_b")

    def test_create_destination(self, alert_client, alert_admin_headers, sample_destination):
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "slack-alerts"
        assert data["url"] == REDACTED
        assert data["url_scheme"] == "slack"
        assert data["enabled"] is True

    def test_a_mirror_secret_that_refuses_answers_503(
        self, alert_client, alert_admin_headers, sample_destination, app_with_alerts, tmp_path
    ):
        """The Role does not name the Secret, so the mirror sync fails after the backend write."""
        from dfe_engine.hunts.alert import AlertDestinationRegistry
        from dfe_engine.secrets import build_secrets
        from tests.support.local_kube_api import local_kube_api, mirror_for

        token_file = tmp_path / "sa-token"
        token_file.write_text("sa-token-placeholder", encoding="utf-8")
        with local_kube_api("sa-token-placeholder") as kube:
            kube.create_empty("someone-elses-secret")
            settings = app_with_alerts.state.settings
            refusing = AlertDestinationRegistry(
                secrets=build_secrets(settings.secrets),
                directory=settings.hunts.alert_destinations_dir,
                mirror=mirror_for(kube, token_file, name="someone-elses-secret"),
            )
            _registries["alert_destinations"].close()
            _registries["alert_destinations"] = refusing

            created = alert_client.post(
                "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
            )
            deleted = alert_client.delete(
                "/api/v1/alerts/destinations/slack-alerts", headers=alert_admin_headers
            )

        assert created.status_code == 503
        assert created.json()["code"] == "secrets_unavailable"
        assert "someone-elses-secret" not in created.text
        assert "forbidden" not in created.text
        assert deleted.status_code == 503

    def test_retrying_a_create_the_mirror_refused_repairs_the_mirror(
        self, alert_client, alert_admin_headers, sample_destination, app_with_alerts, tmp_path
    ):
        """The retry finds the name taken and answers 409, after the runner's copy catches up."""
        from dfe_engine.hunts.alert import AlertDestinationRegistry
        from dfe_engine.secrets import build_secrets
        from tests.support.local_kube_api import SECRET, local_kube_api, mirror_for

        token_file = tmp_path / "sa-token"
        token_file.write_text("sa-token-placeholder", encoding="utf-8")
        with local_kube_api("sa-token-placeholder") as kube:
            settings = app_with_alerts.state.settings
            mirrored = AlertDestinationRegistry(
                secrets=build_secrets(settings.secrets),
                directory=settings.hunts.alert_destinations_dir,
                mirror=mirror_for(kube, token_file),
            )
            _registries["alert_destinations"].close()
            _registries["alert_destinations"] = mirrored

            first = alert_client.post(
                "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
            )
            kube.create_empty(SECRET)
            retried = alert_client.post(
                "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
            )

            mirror = kube.data(SECRET)

        assert first.status_code == 503
        assert retried.status_code == 409
        assert json.loads(mirror["slack-alerts"])["url"] == sample_destination["url"]

    def test_create_then_list(self, alert_client, alert_admin_headers, sample_destination):
        alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        resp = alert_client.get("/api/v1/alerts/destinations", headers=alert_admin_headers)
        data = resp.json()
        assert data["total_size"] == 1
        assert data["items"][0]["name"] == "slack-alerts"
        assert data["items"][0]["url_scheme"] == "slack"

    def test_list_filter_by_hunt(self, alert_client, alert_admin_headers, sample_destination):
        from dfe_engine.api.deps import _registries

        other = {
            "name": "pagerduty-oncall",
            "url": "pagerduty://integration-key",
            "description": "On-call",
            "enabled": True,
        }
        for dest in (sample_destination, other):
            alert_client.post(
                "/api/v1/alerts/destinations",
                json=dest,
                headers=alert_admin_headers,
            )

        hunt_registry = _registries["hunt_configs"]
        hunt_registry.save(
            "alert_filter_hunt",
            {
                "display_name": "Alert filter hunt",
                "cron": "* * * * *",
                "log_buffer": 60,
                "global_target_table_name": "logs_alerts",
                "customers": ["org_a"],
                "rules": [{"rule_name": "some_rule"}],
                "alerts": {"destinations": ["slack-alerts"]},
            },
        )

        resp = alert_client.get(
            "/api/v1/alerts/destinations",
            params={"hunt": "alert_filter_hunt"},
            headers=alert_admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_size"] == 1
        assert data["items"][0]["name"] == "slack-alerts"

        hunt_registry.delete("alert_filter_hunt")

    def test_list_filter_by_hunt_not_found(self, alert_client, alert_admin_headers):
        resp = alert_client.get(
            "/api/v1/alerts/destinations",
            params={"hunt": "missing_hunt"},
            headers=alert_admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_get_destination(self, alert_client, alert_admin_headers, sample_destination):
        alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        resp = alert_client.get(
            "/api/v1/alerts/destinations/slack-alerts",
            headers=alert_admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "slack-alerts"

    def test_get_not_found(self, alert_client, alert_admin_headers):
        resp = alert_client.get(
            "/api/v1/alerts/destinations/nonexistent",
            headers=alert_admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_update_destination(self, alert_client, alert_admin_headers, sample_destination):
        alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        updated = {**sample_destination, "description": "Updated description", "enabled": False}
        resp = alert_client.put(
            "/api/v1/alerts/destinations/slack-alerts",
            json=updated,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["description"] == "Updated description"
        assert resp.json()["enabled"] is False

    def test_delete_destination(self, alert_client, alert_admin_headers, sample_destination):
        alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        resp = alert_client.delete(
            "/api/v1/alerts/destinations/slack-alerts",
            headers=alert_admin_headers,
        )
        assert resp.status_code == 204

        # Verify gone
        resp = alert_client.get(
            "/api/v1/alerts/destinations/slack-alerts",
            headers=alert_admin_headers,
        )
        assert resp.status_code == 404

    def test_duplicate_create(self, alert_client, alert_admin_headers, sample_destination):
        alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=alert_admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"

    def test_viewer_read_allowed(self, alert_client, alert_admin_headers):
        viewer_headers = _session_headers(alert_client.app, "viewer")

        resp = alert_client.get("/api/v1/alerts/destinations", headers=viewer_headers)
        assert resp.status_code == 403

    def test_viewer_write_forbidden(self, alert_client, sample_destination):
        viewer_headers = _session_headers(alert_client.app, "viewer")

        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json=sample_destination,
            headers=viewer_headers,
        )
        assert resp.status_code == 403


class TestTheDestinationUrlIsACredential:
    """An Apprise URL carries the credential for its service, so no read shows one."""

    SECRET_URL = "slack://T00000000/B00000000/X0000000000000000000000/"

    @pytest.fixture
    def analyst_headers(self, app_with_alerts, alert_client):
        """A session holding data_analyst_viewer, the read-only role that reaches alert:read."""
        groups = app_with_alerts.state.group_store
        if groups.get("dfe-analyst-viewers") is None:
            groups.create("dfe-analyst-viewers", roles=["data_analyst_viewer"])
        app_with_alerts.state.account_store.create(
            "analyst", "analyst-pw-4901", groups=["dfe-analyst-viewers"]
        )
        groups.add_member("dfe-analyst-viewers", "analyst")
        return _session_headers(app_with_alerts, "analyst")

    @pytest.fixture
    def stored(self, alert_client, alert_admin_headers):
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json={"name": "slack-alerts", "url": self.SECRET_URL, "enabled": True},
            headers=alert_admin_headers,
        )
        assert resp.status_code == 201, resp.text
        return "slack-alerts"

    def test_the_analyst_role_can_read_a_destination(self, alert_client, analyst_headers, stored):
        """The role this masking exists for: it reads the surface, so the mask is the control."""
        resp = alert_client.get(f"/api/v1/alerts/destinations/{stored}", headers=analyst_headers)

        assert resp.status_code == 200, resp.text

    def test_a_read_shows_the_scheme_and_masks_the_url(self, alert_client, analyst_headers, stored):
        resp = alert_client.get(f"/api/v1/alerts/destinations/{stored}", headers=analyst_headers)

        assert resp.json()["url"] == REDACTED
        assert resp.json()["url_scheme"] == "slack"
        assert self.SECRET_URL not in resp.text

    def test_the_listing_carries_no_url(self, alert_client, analyst_headers, stored):
        resp = alert_client.get("/api/v1/alerts/destinations", headers=analyst_headers)

        assert resp.status_code == 200, resp.text
        assert self.SECRET_URL not in resp.text

    def test_ordering_on_the_url_is_refused(self, alert_client, analyst_headers):
        """The URL is the credential, so a list ordered on it would leak its order."""
        resp = alert_client.get(
            "/api/v1/alerts/destinations", params={"order_by": "url"}, headers=analyst_headers
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_order_by"

    def test_the_mask_written_back_keeps_the_stored_url(
        self, alert_client, alert_admin_headers, stored
    ):
        resp = alert_client.put(
            f"/api/v1/alerts/destinations/{stored}",
            json={"name": stored, "url": REDACTED, "description": "renamed", "enabled": False},
            headers=alert_admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["description"] == "renamed"
        assert resp.json()["url"] == REDACTED
        registry = _registries["alert_destinations"]
        assert registry.get(stored).url == self.SECRET_URL

    def test_a_new_url_written_in_full_replaces_it(self, alert_client, alert_admin_headers, stored):
        resp = alert_client.put(
            f"/api/v1/alerts/destinations/{stored}",
            json={"name": stored, "url": "pagerduty://key-4902", "enabled": True},
            headers=alert_admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["url"] == REDACTED
        registry = _registries["alert_destinations"]
        assert registry.get(stored).url == "pagerduty://key-4902"

    def test_creating_one_from_the_mask_is_refused(self, alert_client, alert_admin_headers):
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json={"name": "from-a-mask", "url": REDACTED, "enabled": True},
            headers=alert_admin_headers,
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "masked_value"
        assert (
            alert_client.get(
                "/api/v1/alerts/destinations/from-a-mask", headers=alert_admin_headers
            ).status_code
            == 404
        )

    def test_the_hunt_engine_still_resolves_the_real_url(self, stored):
        """The mask is on the API read alone -- what dispatches an alert reads the store."""
        registry = _registries["alert_destinations"]

        assert registry.resolve(stored) == self.SECRET_URL

    def test_a_guess_around_a_masked_password_is_answered_the_same_way(
        self, alert_client, alert_admin_headers
    ):
        """Every read shows the URL whole as the mask, so its host and user are never shown."""
        url = "json://svc-4906:pw-4907@hooks.example/notify"
        created = alert_client.post(
            "/api/v1/alerts/destinations",
            json={"name": "json-hook", "url": url, "enabled": True},
            headers=alert_admin_headers,
        )
        assert created.status_code == 201, created.text

        answers = []
        for guess in ("svc-4906@hooks.example", "svc-wrong@elsewhere.example"):
            user, host = guess.split("@")
            resp = alert_client.put(
                "/api/v1/alerts/destinations/json-hook",
                json={"name": "json-hook", "url": f"json://{user}:{REDACTED}@{host}/notify"},
                headers=alert_admin_headers,
            )
            answers.append((resp.status_code, resp.json().get("code")))

        assert answers[0] == answers[1] == (400, "credential_reentry_required")
        assert _registries["alert_destinations"].get("json-hook").url == url


class TestDestinationNameContainment:
    """The name is the destination's file name, so a create must not place it anywhere else."""

    @pytest.mark.parametrize("name", ["../escape", "nested/escape", "..", ""])
    def test_a_name_that_is_not_one_file_name_is_refused(
        self, alert_client, alert_admin_headers, sample_destination, tmp_path, name
    ):
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json={**sample_destination, "name": name},
            headers=alert_admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "validation_error"
        assert not (tmp_path / "escape.yaml").exists()
        assert list((tmp_path / "alert-destinations").iterdir()) == []

    def test_an_absolute_name_writes_nothing_outside_the_directory(
        self, alert_client, alert_admin_headers, sample_destination, tmp_path
    ):
        outside = tmp_path / "outside" / "escape"
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json={**sample_destination, "name": str(outside)},
            headers=alert_admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert not (tmp_path / "outside").exists()

    def test_a_dotted_path_name_reads_as_not_found(self, alert_client, alert_admin_headers):
        resp = alert_client.get("/api/v1/alerts/destinations/%2E%2E", headers=alert_admin_headers)

        assert resp.status_code == 404, resp.text

    def test_a_hunt_name_with_a_leading_slash_links_nothing_and_writes_nothing(
        self, alert_client, alert_admin_headers, sample_destination, tmp_path
    ):
        """The store reads ``/<stored hunt>`` as that hunt, so the link must not write ``/<hunt>``.

        A hunt kept at a subdirectory mirroring the test's own path makes the absolute
        write land inside tmp_path, where the test can see it.
        """
        outside = tmp_path / "outside" / "linked"
        _registries["hunt_configs"].save(str(outside).lstrip("/"), {"cron": "*/5 * * * *"})

        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json={**sample_destination, "hunt_name": str(outside)},
            headers=alert_admin_headers,
        )

        assert resp.status_code == 404, resp.text
        assert not (tmp_path / "outside").exists()
        assert list((tmp_path / "alert-destinations").iterdir()) == []


class TestTheDestinationUrlStaysOffThePod:
    """A destination URL names where the hunt runner posts, so it may not name the runner's own pod or the cloud metadata address."""

    @pytest.mark.parametrize(
        ("url", "status", "code"),
        [
            pytest.param(
                "json://169.254.169.254/latest/meta-data", 422, "host_blocked", id="metadata"
            ),
            pytest.param("jsons://localhost:8443/hook", 422, "host_blocked", id="localhost"),
            pytest.param("form://127.0.0.1:9000/", 422, "host_blocked", id="loopback-form"),
            pytest.param("xml://[::1]/x", 422, "host_blocked", id="loopback-v6"),
            pytest.param(
                "ntfy://169.254.169.254/topic", 422, "host_blocked", id="any-scheme-literal-ip"
            ),
            pytest.param("file:///etc/passwd", 422, "unsupported_url_scheme", id="file"),
            pytest.param(
                "http://hooks.example.test/x", 422, "unsupported_url_scheme", id="bare-http"
            ),
            pytest.param("jsons://hooks.example.test/x", 201, None, id="external-webhook"),
            pytest.param("json://10.0.0.5:8080/hook", 201, None, id="private-network-webhook"),
            pytest.param(
                "slack://T00000000/B00000000/X0000000000000000000000/", 201, None, id="slack"
            ),
            pytest.param(
                "tgram://123456789%3Aabcdefghijklmnopqrstuvwxyzabcdefghi/12315544/",
                201,
                None,
                id="telegram",
            ),
            pytest.param("json://[", 422, "bad_url", id="not-a-url"),
        ],
    )
    def test_create_refuses_a_url_the_runner_may_not_send_to(
        self, alert_client, alert_admin_headers, sample_destination, url, status, code
    ):
        resp = alert_client.post(
            "/api/v1/alerts/destinations",
            json={**sample_destination, "url": url},
            headers=alert_admin_headers,
        )

        assert resp.status_code == status, resp.text
        if code is not None:
            assert resp.json()["code"] == code
            listed = alert_client.get("/api/v1/alerts/destinations", headers=alert_admin_headers)
            assert listed.json()["items"] == []

    def test_a_web_address_is_refused_with_the_scheme_to_write(
        self, alert_client, alert_admin_headers, sample_destination
    ):
        for given, want in (("http", "json://"), ("https", "jsons://")):
            resp = alert_client.post(
                "/api/v1/alerts/destinations",
                json={**sample_destination, "url": f"{given}://hooks.example.test/x"},
                headers=alert_admin_headers,
            )
            assert resp.json()["detail"].endswith(f"Write a webhook as {want}")

    def test_an_update_repointing_the_url_at_the_pod_is_refused(
        self, alert_client, alert_admin_headers, sample_destination
    ):
        created = alert_client.post(
            "/api/v1/alerts/destinations", json=sample_destination, headers=alert_admin_headers
        )
        assert created.status_code == 201, created.text

        resp = alert_client.put(
            "/api/v1/alerts/destinations/slack-alerts",
            json={**sample_destination, "url": "json://127.0.0.1:8080/"},
            headers=alert_admin_headers,
        )

        assert (resp.status_code, resp.json()["code"]) == (422, "host_blocked")


@pytest.mark.parametrize("unconfirmed", [False, True])
def test_a_create_whose_hunt_link_is_refused_can_be_sent_again(
    alert_client, alert_admin_headers, sample_destination, monkeypatch, unconfirmed
):
    _registries["hunt_configs"].save("link_hunt", {"cron": "0 * * * *", "customers": ["acme"]})
    refused = GitopsRemoteError("push failed")
    refused.unconfirmed = unconfirmed

    def refuse(*_args, **_kwargs):
        raise refused

    monkeypatch.setattr(alerts_module, "add_destination_to_hunt", refuse)
    body = {**sample_destination, "hunt_name": "link_hunt"}

    resp = alert_client.post("/api/v1/alerts/destinations", json=body, headers=alert_admin_headers)

    assert resp.status_code == 503, resp.text
    # A hunt may name it once a push may have landed, so then it stays.
    assert (body["name"] in _registries["alert_destinations"]) is unconfirmed


def test_a_destination_name_yaml_reads_as_a_number_is_one_the_hunt_uses():
    assert alert_destination_names_from_config({"alerts": {"destinations": [123, None, "a"]}}) == [
        "123",
        "a",
    ]
