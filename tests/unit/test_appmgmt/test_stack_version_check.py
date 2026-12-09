#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_stack_version_check.py
#  Purpose:      The engine makes each deployed app's release check on Kubernetes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One release check per deployed app, over a real deploy repo and a loopback endpoint.

The deploy repo says which apps are deployed and which versions its pins hold. The
endpoint is a real HTTP server, so a check that was never sent shows as an empty record.
"""

from typing import Literal

import pytest
from scalo.config import settings as scalo_settings
from scalo.crypto import exception_from_config
from scalo.version_check.checker import VersionCheckConfig

from dfe_engine.appmgmt import instances
from dfe_engine.appmgmt.instances import HELMVARS_CLASS
from dfe_engine.settings import DeploymentSettings, DFESettings
from dfe_engine.stack_version_check import (
    RELEASES_CHECK_URL,
    engine_check_config,
    report_stack_versions,
    version_of,
    versions_to_report,
)
from tests.support.releases_endpoint import ReleasesEndpoint, serve_releases

LOADER = "dfe-loader"
RECEIVER = "dfe-receiver"
VRL = "dfe-transform-vrl"
ENGINE = "dfe-engine"
CHART = {
    ENGINE: "v1.22.93",
    LOADER: "v1.18.75",
    RECEIVER: "v1.15.71",
    VRL: "v1.1.50",
    "dfe-ui": "v1.7.46",
}
PIN = "overrides:\n  apps:\n    dfe-loader: 'v2.0.0@sha256:{digest}'\n"


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("v1.2.3", "1.2.3"),
        ("1.2.3", "1.2.3"),
        ("v1.2.3-rc.1", "1.2.3-rc.1"),
        ("v1.2.3@sha256:abc", "1.2.3"),
        ("ghcr.io/hyperi-io/dfe-loader:v1.2.3@sha256:abc", "1.2.3"),
        ("  v1.2.3  ", "1.2.3"),
        ("voyager", "voyager"),
        ("", ""),
        ("@sha256:abc", ""),
        ("registry.example:5000/dfe-loader@sha256:abc", ""),
    ],
)
def test_version_of(reference, expected):
    assert version_of(reference) == expected


@pytest.mark.parametrize(
    ("configured", "overrides", "deployed", "expected"),
    [
        pytest.param(
            CHART, {}, {LOADER, RECEIVER}, {LOADER: "1.18.75", RECEIVER: "1.15.71"}, id="chart"
        ),
        pytest.param(CHART, {}, set(), {}, id="nothing deployed"),
        pytest.param(
            CHART, {}, {"dfe-fetcher"}, {}, id="deployed app the chart has no version for"
        ),
        pytest.param(
            CHART, {LOADER: "v2.0.0@sha256:a"}, {LOADER}, {LOADER: "2.0.0"}, id="a pin wins"
        ),
        pytest.param(
            {},
            {LOADER: "v2.0.0@sha256:a"},
            {LOADER},
            {LOADER: "2.0.0"},
            id="a pin with no chart version",
        ),
        pytest.param(
            CHART,
            {"dfe-schemas": "v0.2.32"},
            {LOADER},
            {LOADER: "1.18.75"},
            id="a pin for what is not deployed",
        ),
        pytest.param(
            CHART,
            {},
            {ENGINE, LOADER},
            {LOADER: "1.18.75"},
            id="the engine is left to its own check",
        ),
        pytest.param({LOADER: ""}, {}, {LOADER}, {}, id="a blank chart version"),
        pytest.param(
            CHART,
            {LOADER: "@sha256:a"},
            {LOADER},
            {},
            id="a pin that names no version is not guessed",
        ),
    ],
)
def test_versions_to_report(configured, overrides, deployed, expected):
    assert versions_to_report(configured, overrides, deployed) == expected


def test_each_check_gets_its_own_settings_object():
    # check_on_startup writes the product and version into the object, and its thread reads them later.
    assert engine_check_config() is not engine_check_config()
    assert engine_check_config().api_url == RELEASES_CHECK_URL


@pytest.mark.parametrize(
    ("operator_sets", "expected"),
    [
        (None, "public-rest"),
        (
            {
                "name": "corp-proxy",
                "reason": "the proxy re-signs with P-256",
                "signatures": "public_pki",
            },
            "corp-proxy",
        ),
    ],
    ids=["default", "operator-wins"],
)
def test_the_releases_endpoint_takes_public_rest_unless_an_operator_names_another(
    operator_sets, expected
):
    key = "version_check.tls.exception"
    scalo_settings.set(key, operator_sets)
    try:
        config = engine_check_config()
        named = exception_from_config(scalo_settings.get(key))
        assert named is not None
        assert named.name == expected
        # Setting the default leaves the other version_check keys as the cascade had them.
        assert config.enabled is False
        assert config.api_url == RELEASES_CHECK_URL
    finally:
        scalo_settings.set(key, None)


def _settings(
    target: Literal["kubernetes", "docker", "unknown"], versions: dict[str, str]
) -> DFESettings:
    return DFESettings(
        env="dev", deployment=DeploymentSettings(target=target), stack_app_versions=versions
    )


def _deploy(crud, *services: str) -> None:
    for service in services:
        app = instances.instance_of(service, "default")
        crud.put(HELMVARS_CLASS, app.overlay_name, instances.initial_overlay(app), actor="alice")


def _report(settings, gitcrud, endpoint: ReleasesEndpoint, *, enabled: bool = True) -> list:
    """Run the report against the endpoint and wait for every check it started."""

    def config() -> VersionCheckConfig:
        return VersionCheckConfig(enabled=enabled, api_url=endpoint.url, send_instance_id=False)

    threads = report_stack_versions(settings, gitcrud, config)
    for thread in threads:
        thread.join(timeout=10)
    return threads


@pytest.mark.parametrize(
    ("target", "enabled", "versions", "deployed", "expected"),
    [
        pytest.param(
            "kubernetes",
            True,
            CHART,
            (ENGINE, LOADER, RECEIVER),
            {LOADER: "1.18.75", RECEIVER: "1.15.71"},
            id="k8s sends each deployed app",
        ),
        pytest.param("kubernetes", True, CHART, (), {}, id="k8s with nothing deployed"),
        pytest.param("kubernetes", True, {}, (LOADER,), {}, id="k8s with no chart versions"),
        pytest.param("kubernetes", False, CHART, (LOADER,), {}, id="k8s with the check opted out"),
        pytest.param(
            "docker", True, CHART, (LOADER,), {}, id="docker leaves the apps to themselves"
        ),
        pytest.param("unknown", True, CHART, (LOADER,), {}, id="an unstated target sends nothing"),
    ],
)
def test_report_stack_versions(crud, target, enabled, versions, deployed, expected):
    _deploy(crud, *deployed)
    with serve_releases() as endpoint:
        threads = _report(_settings(target, versions), crud, endpoint, enabled=enabled)

        assert endpoint.received() == expected
        assert len(threads) == len(expected)


def test_a_deploy_repo_pin_wins_over_the_chart(crud):
    _deploy(crud, LOADER, RECEIVER)
    (crud.repo_path / "pins.yaml").write_text(PIN.format(digest="a" * 64))
    with serve_releases() as endpoint:
        _report(_settings("kubernetes", CHART), crud, endpoint)

        assert endpoint.received() == {LOADER: "2.0.0", RECEIVER: "1.15.71"}


def test_no_deploy_repo_says_nothing_is_deployed(crud):
    with serve_releases() as endpoint:
        threads = _report(_settings("kubernetes", CHART), None, endpoint)

        assert threads == []
        assert endpoint.received() == {}


def test_an_unreadable_deploy_repo_never_raises():
    with serve_releases() as endpoint:
        threads = _report(_settings("kubernetes", CHART), object(), endpoint)

        assert threads == []
        assert endpoint.received() == {}


def test_an_endpoint_that_is_down_never_raises(crud):
    _deploy(crud, LOADER)

    def config() -> VersionCheckConfig:
        return VersionCheckConfig(enabled=True, api_url="http://127.0.0.1:9/check", timeout=1.0)

    threads = report_stack_versions(_settings("kubernetes", CHART), crud, config)
    for thread in threads:
        thread.join(timeout=10)

    assert len(threads) == 1
