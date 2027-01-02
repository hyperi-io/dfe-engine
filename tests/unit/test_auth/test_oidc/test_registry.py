#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_oidc/test_registry.py
#  Purpose:      Tests for OIDCProviderRegistry YAML-backed CRUD
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import inspect
import json
import typing

import pytest
from prometheus_client.parser import text_string_to_metric_families
from scalo.metrics import create_metrics

from dfe_engine.auth.oidc.models import GroupResolutionConfig, OIDCProvider
from dfe_engine.auth.oidc.registry import PROVIDERS_SKIPPED, OIDCProviderRegistry, ProviderMetrics
from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.yaml_utils import yaml_load
from tests.support.unreadable_yaml import UNREADABLE


def _make_google_provider() -> OIDCProvider:
    return OIDCProvider(
        type="google",
        enabled=True,
        display_name="Google Workspace",
        issuer="https://accounts.google.com",
        client_id_env="GOOGLE_CLIENT_ID",
        groups=GroupResolutionConfig(
            mode="api",
            service_account_json_env="GOOGLE_SA_JSON",
            domain="example.com",
        ),
    )


def _make_generic_provider(*, enabled: bool = True) -> OIDCProvider:
    return OIDCProvider(
        type="generic",
        enabled=enabled,
        display_name="Generic SSO",
        issuer="https://sso.example.com",
        client_id_env="SSO_CLIENT_ID",
    )


class TestOIDCProviderRegistryCreate:
    def test_create_success(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        provider = _make_generic_provider()
        result = registry.create("my-sso", provider)
        assert result.type == "generic"
        assert result.display_name == "Generic SSO"

    def test_create_writes_yaml_file(self, tmp_path):
        oidc_dir = tmp_path / "oidc"
        registry = OIDCProviderRegistry(oidc_dir)
        registry.create("my-sso", _make_generic_provider())
        assert (oidc_dir / "my-sso.yaml").exists()

    def test_create_duplicate_raises_value_error(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        with pytest.raises(ValueError, match="my-sso"):
            registry.create("my-sso", _make_generic_provider())

    def test_create_creates_dir_if_not_exists(self, tmp_path):
        oidc_dir = tmp_path / "new" / "oidc"
        assert not oidc_dir.exists()
        registry = OIDCProviderRegistry(oidc_dir)
        registry.create("test", _make_generic_provider())
        assert oidc_dir.exists()

    def test_create_name_not_stored_as_field_in_yaml(self, tmp_path):
        """Provider name is the filename stem -- NOT a field in the YAML body."""
        oidc_dir = tmp_path / "oidc"
        registry = OIDCProviderRegistry(oidc_dir)
        registry.create("my-sso", _make_generic_provider())
        data = yaml_load(oidc_dir / "my-sso.yaml")
        # The name field doesn't exist on OIDCProvider -- confirmed absent
        assert "name" not in data

    def test_create_returns_provider_object(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        provider = _make_google_provider()
        result = registry.create("google", provider)
        assert isinstance(result, OIDCProvider)
        assert result.type == "google"


class TestOIDCProviderRegistryGet:
    def test_get_existing(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        result = registry.get("my-sso")
        assert result is not None
        assert result.type == "generic"
        assert result.issuer == "https://sso.example.com"

    def test_get_nonexistent_returns_none(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        assert registry.get("nonexistent") is None

    def test_get_google_provider_preserves_group_config(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("google", _make_google_provider())
        result = registry.get("google")
        assert result is not None
        assert result.groups.mode == "api"
        assert result.groups.domain == "example.com"

    def test_get_persists_across_fresh_registry_instance(self, tmp_path):
        """Data persists to YAML and can be read by a new registry instance."""
        oidc_dir = tmp_path / "oidc"
        registry1 = OIDCProviderRegistry(oidc_dir)
        registry1.create("my-sso", _make_generic_provider())

        registry2 = OIDCProviderRegistry(oidc_dir)
        result = registry2.get("my-sso")
        assert result is not None
        assert result.display_name == "Generic SSO"


class TestOIDCProviderRegistryList:
    def test_list_empty(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        assert registry.list() == []

    def test_list_returns_name_provider_tuples(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("alpha", _make_generic_provider())
        results = registry.list()
        assert len(results) == 1
        name, provider = results[0]
        assert name == "alpha"
        assert isinstance(provider, OIDCProvider)

    def test_list_sorted_by_name(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("zebra", _make_generic_provider())
        registry.create("alpha", _make_generic_provider())
        registry.create("middle", _make_generic_provider())
        names = [name for name, _ in registry.list()]
        assert names == ["alpha", "middle", "zebra"]

    def test_list_multiple_providers(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("sso", _make_generic_provider())
        registry.create("google", _make_google_provider())
        results = registry.list()
        assert len(results) == 2


UNLOADABLE_PROVIDER_FILES = [
    pytest.param("invalid", b"type: not-a-provider-type\n", id="a-type-the-model-refuses"),
    pytest.param("invalid", b"- generic\n- google\n", id="a-list-at-the-top"),
    pytest.param("unreadable", b"type: [generic\nissuer: : :\n", id="yaml-that-does-not-parse"),
    pytest.param("unreadable", b"\xff\xfe type: generic\n", id="bytes-that-are-not-utf-8"),
    *(pytest.param("unreadable", text.encode(), id=name) for name, text in UNREADABLE.items()),
]


def _skips(manager) -> dict[str, float]:
    """The registry's skip counter by reason, as the engine's /metrics serves it."""
    return {
        sample.labels["reason"]: sample.value
        for family in text_string_to_metric_families(manager.metrics_text)
        for sample in family.samples
        if sample.name == PROVIDERS_SKIPPED
    }


def test_an_emptied_provider_file_is_damaged_not_a_default_provider(tmp_path) -> None:
    registry = OIDCProviderRegistry(tmp_path)
    (tmp_path / "corp.yaml").write_text("")

    assert registry.damaged() == [tmp_path / "corp.yaml"]
    assert registry.list() == []


class TestAProviderFileThatDoesNotLoad:
    """One bad file must not take the listing, and so every other provider, down with it."""

    @pytest.mark.parametrize(("reason", "content"), UNLOADABLE_PROVIDER_FILES)
    def test_it_is_left_out_and_counted_while_the_others_list(self, tmp_path, reason, content):
        manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
        registry = OIDCProviderRegistry(tmp_path / "oidc", metrics=ProviderMetrics(manager))
        registry.create("alpha", _make_generic_provider())
        registry.create("zulu", _make_generic_provider())
        (tmp_path / "oidc" / "middle.yaml").write_bytes(content)

        names = [name for name, _ in registry.list()]

        assert names == ["alpha", "zulu"]
        assert registry.damaged() == [tmp_path / "oidc" / "middle.yaml"]
        assert _skips(manager) == {reason: 1.0}
        for read in (registry.get, registry.update):
            with pytest.raises(UnreadableResourceError, match="'middle' does not load"):
                read("middle")

    def test_one_that_cannot_be_opened_is_not_called_invalid(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path)
        (tmp_path / "middle.yaml").mkdir()

        with pytest.raises(UnreadableResourceError, match="'middle' can't be read: Is a directory"):
            registry.get("middle")

    def test_it_is_reported_once_until_it_loads_clean(self, tmp_path, audit_events):
        manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
        registry = OIDCProviderRegistry(tmp_path / "oidc", metrics=ProviderMetrics(manager))
        middle = tmp_path / "oidc" / "middle.yaml"
        middle.write_text("type: nope\n", encoding="utf-8")

        registry.list()
        registry.list()
        middle.write_text("type: generic\nissuer: https://sso.example.com\n", encoding="utf-8")
        assert [name for name, _ in registry.list()] == ["middle"]
        middle.write_text("type: nope\n", encoding="utf-8")
        registry.list()

        reports = [e for e in audit_events if e["event"].startswith("OIDC provider file skipped")]
        assert len(reports) == 2
        assert _skips(manager) == {"invalid": 2.0}

    def test_the_log_names_the_file_and_the_failure_class_never_its_values(
        self, tmp_path, audit_events
    ):
        """The validation text quotes the file's values, and a traceback would carry it too."""
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        (tmp_path / "oidc" / "middle.yaml").write_text(
            "type: sentinel-type-7731\n", encoding="utf-8"
        )

        registry.list()

        (line,) = [e for e in audit_events if e["event"].startswith("OIDC provider file skipped")]
        assert (line["file"], line["reason"], line["error_type"]) == (
            "middle.yaml",
            "invalid",
            "ValidationError",
        )
        assert "exception" not in line
        assert "error" not in line
        assert "sentinel-type-7731" not in json.dumps(audit_events, default=str)


INCOMPLETE_PROVIDER_FILES = [
    pytest.param("type: generic\nclient_id: c\n", ["issuer"], id="generic-no-issuer"),
    pytest.param(
        "type: okta\nissuer: https://acme.okta.com\nclient_id: c\ngroups: {mode: api}\n",
        ["groups.okta_domain", "groups.api_token"],
        id="okta-api-no-directory",
    ),
    pytest.param(
        "type: entra_id\nissuer: https://login.microsoftonline.com/t/v2.0\nclient_id: c\n"
        "groups: {mode: api}\n",
        ["groups.tenant_id", "groups.client_secret"],
        id="entra-api-no-directory",
    ),
    pytest.param(
        "type: google\nissuer: https://accounts.google.com\nclient_id: c\n"
        "groups: {mode: token_claim}\n",
        ["groups.mode"],
        id="google-wrong-mode",
    ),
]


def _field_warnings(events: list[dict]) -> list[dict]:
    """The warnings that name a stored provider breaking its type's field rules."""
    return [e for e in events if "field rules" in e["event"]]


class TestAStoredProviderThatBreaksTheFieldRules:
    """The API refuses these on a write. One already stored still loads, and says what it lacks."""

    @pytest.mark.parametrize(("content", "fields"), INCOMPLETE_PROVIDER_FILES)
    def test_it_loads_and_the_log_names_its_fields(self, tmp_path, audit_events, content, fields):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        (tmp_path / "oidc" / "acme.yaml").write_text(content, encoding="utf-8")

        assert [name for name, _ in registry.list()] == ["acme"]

        (line,) = _field_warnings(audit_events)
        assert (line["provider"], line["fields"]) == ("acme", fields)
        assert "'acme'" in line["event"]
        assert line["event"].endswith(f": {', '.join(fields)}")

    def test_it_is_logged_once_until_its_problems_change(self, tmp_path, audit_events):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        acme = tmp_path / "oidc" / "acme.yaml"
        okta = "type: okta\nissuer: https://acme.okta.com\nclient_id: c\n"
        half = okta + "groups: {mode: api, okta_domain: acme.okta.com}\n"

        acme.write_text(okta + "groups: {mode: api}\n", encoding="utf-8")
        registry.list()
        registry.list()
        acme.write_text(half, encoding="utf-8")
        registry.list()
        acme.write_text(okta, encoding="utf-8")
        registry.list()
        acme.write_text(half, encoding="utf-8")
        registry.list()

        assert [line["fields"] for line in _field_warnings(audit_events)] == [
            ["groups.okta_domain", "groups.api_token"],
            ["groups.api_token"],
            ["groups.api_token"],
        ]

    def test_a_complete_provider_logs_nothing(self, tmp_path, audit_events):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("sso", _make_generic_provider())

        registry.list()

        assert _field_warnings(audit_events) == []

    def test_the_log_holds_no_stored_value(self, tmp_path, audit_events):
        """A credential pasted where an env var name or a path belongs must not reach the log."""
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        (tmp_path / "oidc" / "acme.yaml").write_text(
            "type: okta\nclient_id: sentinel-7731\nclient_secret_env: sentinel-7731\n"
            "client_secret_path: sentinel-7731\n"
            "groups: {mode: api, okta_domain: sentinel-7731, client_secret_env: sentinel-7731}\n",
            encoding="utf-8",
        )

        registry.list()

        assert len(_field_warnings(audit_events)) == 1
        assert "sentinel-7731" not in json.dumps(audit_events, default=str)


class TestOIDCProviderRegistryUpdate:
    def test_update_display_name(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        updated = registry.update("my-sso", display_name="Updated SSO")
        assert updated.display_name == "Updated SSO"

    def test_update_enabled_flag(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider(enabled=True))
        updated = registry.update("my-sso", enabled=False)
        assert updated.enabled is False

    def test_update_persists(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        registry.update("my-sso", display_name="New Name")
        result = registry.get("my-sso")
        assert result is not None
        assert result.display_name == "New Name"

    def test_update_preserves_other_fields(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        updated = registry.update("my-sso", display_name="New Name")
        assert updated.issuer == "https://sso.example.com"
        assert updated.type == "generic"

    def test_update_nonexistent_raises_key_error(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        with pytest.raises(KeyError, match="nonexistent"):
            registry.update("nonexistent", display_name="X")

    def test_update_sync_status_fields(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        updated = registry.update(
            "my-sso",
            last_sync_at="2026-01-01T00:00:00Z",
            last_sync_status="ok",
        )
        assert updated.last_sync_at == "2026-01-01T00:00:00Z"
        assert updated.last_sync_status == "ok"


class TestOIDCProviderRegistryDelete:
    def test_delete_existing(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        registry.create("my-sso", _make_generic_provider())
        registry.delete("my-sso")
        assert registry.get("my-sso") is None

    def test_delete_removes_file(self, tmp_path):
        oidc_dir = tmp_path / "oidc"
        registry = OIDCProviderRegistry(oidc_dir)
        registry.create("my-sso", _make_generic_provider())
        registry.delete("my-sso")
        assert not (oidc_dir / "my-sso.yaml").exists()

    def test_delete_nonexistent_raises_key_error(self, tmp_path):
        registry = OIDCProviderRegistry(tmp_path / "oidc")
        with pytest.raises(KeyError, match="nonexistent"):
            registry.delete("nonexistent")


class TestANameThatIsAPath:
    """Every lookup joins the name onto the providers directory, so one must not climb out."""

    NAME = "../elsewhere/outside"

    @pytest.fixture
    def outside(self, tmp_path):
        OIDCProviderRegistry(tmp_path / "elsewhere").create("outside", _make_generic_provider())
        return tmp_path / "elsewhere" / "outside.yaml"

    @pytest.fixture
    def registry(self, tmp_path):
        return OIDCProviderRegistry(tmp_path / "oidc")

    def test_get_finds_nothing(self, registry, outside):
        assert registry.get(self.NAME) is None

    def test_update_leaves_the_file_alone(self, registry, outside):
        before = outside.read_text()

        with pytest.raises(KeyError):
            registry.update(self.NAME, display_name="rewritten")

        assert outside.read_text() == before

    def test_delete_leaves_the_file_alone(self, registry, outside):
        with pytest.raises(KeyError):
            registry.delete(self.NAME)

        assert outside.exists()

    def test_create_writes_nothing(self, registry, tmp_path):
        with pytest.raises(ValueError, match="Invalid OIDC provider name"):
            registry.create("../elsewhere/planted", _make_generic_provider())

        assert not (tmp_path / "elsewhere" / "planted.yaml").exists()


@pytest.mark.parametrize(
    "method",
    [name for name, value in vars(OIDCProviderRegistry).items() if inspect.isfunction(value)],
)
def test_every_method_annotation_evaluates(method):
    """The class defines ``list``, so an annotation naming the builtin must not resolve to it."""
    hints = typing.get_type_hints(getattr(OIDCProviderRegistry, method))

    assert "return" in hints
