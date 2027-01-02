#  Project:      dfe-engine
#  File:         gitcrud/versioned.py
#  Purpose:      The version envelope a versioned gitcrud class stores, and its version list
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The version envelope of a versioned gitcrud class.

Monotonic INTEGER versions per artifact, each an immutable snapshot beside the
metadata of who published it and why::

    current: 2            # latest PUBLISHED version (consumers read this)
    deployed: 1           # what Argo/the cluster actually has (commit != deployment)
    status: published     # draft | published
    draft: {...}          # the mutable working payload (None once published, no edits)
    versions:
      1: {by: kaz, message: "...", spec: {...}}
      2: {by: kaz, message: "...", spec: {...}}

Writes go through the governed write path, which owns the commit, review routing
and audit. This module holds the envelope's key names and reads its version list.
"""

from typing import Any

from .engine import GitCrud, ResourceNotFoundError

VERSIONS_KEY = "versions"
"""Envelope key holding the version map. Public so a caller building an envelope
for this same lifecycle shares the name rather than restating it."""

SPEC_KEY = "spec"
"""Per-version key holding the immutable payload."""


class VersionConflictError(Exception):
    """Raised on an attempt to overwrite an existing published version."""


def list_versions(crud: GitCrud, cls: str, name: str) -> list[int]:
    """Ascending published version numbers of one artifact, empty when it does not exist.

    Args:
        crud: The deploy repo.
        cls: The resource class, which must be versioned.
        name: The artifact.

    Returns:
        The version numbers.

    Raises:
        ValueError: *cls* is not versioned, or the artifact keys its versions by anything but
            integers, as a model that owns its own envelope does (the ``sources`` class
            uses semver).
    """
    if not crud.resource_class(cls).versioned:
        raise ValueError(
            f"resource class {cls!r} is not versioned (versioned=False); "
            "edit it directly via GitCrud, or set versioned=True to opt in"
        )
    try:
        envelope: dict[str, Any] = crud.get(cls, name)
    except ResourceNotFoundError:
        return []
    try:
        return sorted(int(key) for key in (envelope.get(VERSIONS_KEY) or {}).keys())
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(
            "resource carries a self-managed (non-integer) version envelope; "
            "its lifecycle is owned by its own model"
        ) from exc
