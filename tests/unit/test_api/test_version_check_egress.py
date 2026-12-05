"""The unit suite must not post to the release endpoint on app creation."""

from scalo.version_check.checker import VersionCheckConfig

from dfe_engine.stack_version_check import engine_check_config


def test_version_check_is_disabled_under_test():
    # tests/conftest.py pins version_check.enabled off before scalo's cascade
    # loads. create_app() resolves its config through the same call.
    cfg = VersionCheckConfig.from_cascade_or(api_url="https://releases.example.test/check")
    assert cfg.enabled is False


def test_the_apps_checks_share_the_engines_switch():
    # One version_check.enabled stops the engine's own check and the ones it makes for the apps.
    assert engine_check_config().enabled is False
