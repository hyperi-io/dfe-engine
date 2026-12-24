"""Tests for hunt config registry helpers."""

import pytest

from dfe_engine.hunts.hunt_config_registry import (
    HuntConfigRegistry,
    default_display_name,
    resolve_display_name,
    strip_identity_fields_from_yaml,
)


class TestHuntNaming:
    def test_default_display_name(self):
        assert default_display_name("api_test_hunt") == "Api test hunt"
        assert default_display_name("my-hunt") == "My hunt"
        assert default_display_name("Test") == "Test"

    def test_resolve_display_name_prefers_display_name(self):
        assert resolve_display_name({"display_name": "Custom"}, "file") == "Custom"

    def test_resolve_display_name_legacy_name_field(self):
        assert resolve_display_name({"name": "Legacy"}, "file") == "Legacy"

    def test_strip_identity_fields(self):
        out = strip_identity_fields_from_yaml(
            {"name": "id", "hunt_id": "x", "display_name": "D", "cron": "*"}
        )
        assert "name" not in out
        assert "hunt_id" not in out
        assert out["display_name"] == "D"


@pytest.mark.parametrize(
    ("rules", "named"),
    [
        ("[certutil, {rule_name: other}]", ["certutil", "other"]),
        ("['  certutil ']", ["certutil"]),
        ("[{rule_name: 4625}]", ["4625"]),
        ("[{table: x}, 7, '']", []),
        ("certutil", []),
        ("", []),
    ],
    ids=["bare name", "padded name", "number", "no name", "not a list", "empty"],
)
def test_a_hunt_references_every_rule_the_runner_would_run(tmp_path, rules, named):
    (tmp_path / "nightly.yaml").write_text(f"rules: {rules}\n", encoding="utf-8")
    registry = HuntConfigRegistry(hunts_directory=tmp_path, writable=True, refresh_interval=0)
    try:
        [hunt] = registry.list_hunts()
        assert hunt["rules"] == named
        assert all(registry.hunt_names_referencing_rule(name) == ["nightly"] for name in named)
    finally:
        registry.close()
