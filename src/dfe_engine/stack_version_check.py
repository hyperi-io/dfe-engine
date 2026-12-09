#  Project:      dfe-engine
#  File:         stack_version_check.py
#  Purpose:      Make the release check of every deployed app from the engine on Kubernetes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The engine's release checks for the apps it deploys.

Kubernetes app pods have no internet egress, so the chart turns their own startup check
off and gives the engine every app's version as ``stack_app_versions``. The engine makes
one scalo check per deployed app, built from the same configuration as its own, so one
``version_check.enabled: false`` stops all of them. A deploy-repo pin names the version
actually running and wins over the chart's.
"""

import re
import threading
from collections.abc import Callable, Mapping
from typing import Any

from scalo.config import settings as scalo_settings
from scalo.logger import logger
from scalo.version_check import check_on_startup
from scalo.version_check.checker import VersionCheckConfig

from dfe_engine.appmgmt import instances
from dfe_engine.appmgmt.scaling import DeployTarget
from dfe_engine.gitops.pins import component_overrides, load_pins
from dfe_engine.outbound_tls import PUBLIC_REST, exception_config

ENGINE_PRODUCT = "dfe-engine"
RELEASES_CHECK_URL = "https://releases.hyperi.io/api/v1/check"
TLS_EXCEPTION_KEY = "version_check.tls.exception"

_LEADING_V = re.compile(r"^v(?=\d)")


def engine_check_config() -> VersionCheckConfig:
    """Return the cascade's release-check keys over the releases endpoint, as a new object.

    A new one each call: ``check_on_startup`` writes the product and version into it
    and its thread reads them later. The releases endpoint is public SaaS, so
    ``version_check.tls.exception`` defaults to ``public-rest`` unless a config layer sets one.
    """
    if scalo_settings.get(TLS_EXCEPTION_KEY, None) is None:
        scalo_settings.set(TLS_EXCEPTION_KEY, exception_config(PUBLIC_REST))
    return VersionCheckConfig.from_cascade_or(api_url=RELEASES_CHECK_URL)


def version_of(reference: str) -> str:
    """Return the version in ``v1.2.3``, ``v1.2.3@sha256:...`` or ``repo/name:v1.2.3@...``.

    The leading ``v`` is dropped, as the apps report it. Empty when no tag is named.
    """
    tag = reference.strip().partition("@")[0].rpartition(":")[2]
    return "" if "/" in tag else _LEADING_V.sub("", tag)


def versions_to_report(
    configured: Mapping[str, str], overrides: Mapping[str, str], deployed: set[str]
) -> dict[str, str]:
    """Return app to version for each deployed app but the engine, pins over the chart.

    Args:
        configured: App name to version, as the chart passes it.
        overrides: App name to pinned reference from the deploy repo.
        deployed: The apps the deploy repo has an instance of.
    """
    reported: dict[str, str] = {}
    for name in sorted((set(configured) | set(overrides)) & deployed - {ENGINE_PRODUCT}):
        version = version_of(overrides.get(name) or configured.get(name, ""))
        if version:
            reported[name] = version
    return reported


def report_stack_versions(
    settings: Any,
    gitcrud: Any,
    config_factory: Callable[[], VersionCheckConfig] = engine_check_config,
) -> list[threading.Thread]:
    """Start one release check per deployed app and return the threads. Never raises.

    Blocking, since it reads the deploy repo. Returns nothing off Kubernetes, with the
    check disabled, with no chart versions, or with no deploy repo to say what is deployed.

    Args:
        settings: The engine settings.
        gitcrud: The deploy repo, or None where gitops is off.
        config_factory: Builds the check settings, one object per app.
    """
    if settings.deployment.target != DeployTarget.KUBERNETES or not settings.stack_app_versions:
        return []
    if gitcrud is None or not config_factory().enabled:
        logger.debug("stack version check skipped: no deploy repo or version_check disabled")
        return []
    try:
        deployed = {instance.service for instance in instances.list_instances(gitcrud)}
        with gitcrud.reading():
            overrides = component_overrides(load_pins(gitcrud.repo_path))
        reported = versions_to_report(settings.stack_app_versions, overrides, deployed)
        started = (
            check_on_startup(product=name, version=version, config=config_factory())
            for name, version in reported.items()
        )
        return [thread for thread in started if thread is not None]
    except Exception as exc:  # a release check must never break startup
        logger.debug("stack version check unavailable", error=str(exc))
        return []
