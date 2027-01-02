#  Project:      dfe-engine
#  File:         appmgmt/seed_instances.py
#  Purpose:      Seed a deployment's default app instances into its deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The default app set a deployment starts with, written into the deploy repo.

An app instance IS its values overlay, so a deploy repo holding none deploys no
apps and the API lists no instances. On Kubernetes the forgejo setup job writes
that first set as it creates the repo. A Compose deployment has no such job, so
the engine writes it at startup - from the same manifest, with the same marker,
so the two seeds cannot disagree about what a profile runs.

Only single-deployment apps are seeded. A per-config app's instance IS a source's
processing step, so one appears when the source is written and ``derived`` is
what writes it.

The marker records what this deployment has already been OFFERED, which is a
different question from what ``values/`` currently holds: deleting an overlay is
how an operator turns an app off, and the seed must never bring it back.
"""

from __future__ import annotations

from typing import Any

from scalo.logger import logger

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ConcurrencyConflictError
from dfe_engine.gitops.repo import (
    GitopsFileExistsError,
    GitopsHeadMovedError,
    GitopsPutBackError,
)
from dfe_engine.yaml_utils import yaml_dump_string

from . import instances
from .catalogue import APP_CATALOGUE, Multiplicity
from .derived import ENGINE_ACTOR

SEED_INSTANCE = "default"
"""Instance name every seeded overlay carries. The forgejo job's ``seedInstance``."""

MARKER_FILE = ".seeded-apps"
"""Repo-root file listing the offered apps, one per line. The job's ``seedMarker``."""


def default_services(profile: str) -> list[str]:
    """The single-deployment apps this profile runs without being asked.

    The same rule dfe-infra's composition applies to build the k8s seed list, read
    from the same manifest: an app may be deployed where it is offered, and is
    deployed unasked where its ``default_in`` says so or says nothing at all.
    """
    return sorted(
        service
        for service, app in APP_CATALOGUE.items()
        if app.multiplicity is Multiplicity.SINGLE and app.runs_unasked_in(profile)
    )


def marked_offered(gc: GitCrud) -> set[str]:
    """The apps the deployment's marker says it was stood up with.

    Written by whichever deployer seeded the repo - the Kubernetes setup job or the
    engine on Compose - so it is the deployer's own record of its baseline, which the
    overlays under ``values/`` stop being the moment anything edits or deletes one.
    """
    with gc.reading():
        marker = gc.repo_path / MARKER_FILE
        if not marker.is_file():
            return set()
        text = marker.read_text(encoding="utf-8")
    return {line.strip() for line in text.splitlines() if line.strip()}


def _already_offered(gc: GitCrud) -> set[str]:
    """The apps this deployment has already been offered.

    An overlay present now counts as offered whether or not the marker names it,
    which covers both a repo predating the marker and an overlay somebody wrote by
    hand - neither is overwritten by the seed.
    """
    offered = {i.service for i in instances.list_instances(gc) if i.instance == SEED_INSTANCE}
    return offered | marked_offered(gc)


def seed_default_instances(gc: GitCrud, settings: Any) -> list[str]:
    """Write the profile's default app overlays that this deployment has not been offered.

    Returns the apps seeded, in the order they were written. One commit carries
    every overlay and the marker together: a marker recorded without its overlays
    would turn those apps off permanently, and overlays without the marker would
    be seeded again on the next start.

    Raises:
        DeployRepoBusyError: The deploy repo kept changing under the write.
    """
    profile = (settings.deployment.profile or "").strip()
    if not profile:
        logger.info("Deployment states no profile, so no default app instances were seeded")
        return []

    return gc.retry_on_conflict(lambda: _seed(gc, profile))


def _seed(gc: GitCrud, profile: str) -> list[str]:
    """Seed *profile*'s apps onto the head they were judged against.

    Raises:
        ConcurrencyConflictError: The deploy repo changed since it was read.
    """
    head = gc.head_revision()
    offered = _already_offered(gc)
    artifacts: dict[str, str] = {}
    seeded: list[str] = []
    for service in default_services(profile):
        if service in offered:
            continue
        app = instances.instance_of(service, SEED_INSTANCE)
        doc = instances.initial_overlay(app)
        # Published below in one commit with the marker, past the write that runs the check.
        gc.check(instances.HELMVARS_CLASS, app.overlay_name, doc)
        artifacts[instances.overlay_file(gc, app)] = yaml_dump_string(doc)
        seeded.append(service)

    if not seeded:
        return []

    artifacts[MARKER_FILE] = "".join(f"{name}\n" for name in sorted(offered | set(seeded)))
    message = build_message(
        CommitContext(
            ctype="seed",
            scope=profile,
            summary="default app instances",
            actor=ENGINE_ACTOR,
            role="helmvars:write",
        )
    )
    try:
        # An empty repo has no head to hold the write to, so the overlays have to be new too.
        gc.repo.publish(
            artifacts,
            message,
            expected_head=head,
            create_only=True,
            edits=[MARKER_FILE],
            admit=gc.admit_publish,
        )
    except (GitopsFileExistsError, GitopsHeadMovedError, GitopsPutBackError) as exc:
        raise ConcurrencyConflictError(instances.HELMVARS_CLASS, MARKER_FILE, {}, head) from exc
    return seeded
