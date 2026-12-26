#  Project:      dfe-engine
#  File:         gitcrud/__init__.py
#  Purpose:      Generic YAML-in-git CRUD engine - the Governed Ops foundation
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Governed Ops: one generic git-native CRUD engine for every YAML resource class.

Every CRUD resource in DFE is YAML in git, so a single engine handles them all the
same way and RBAC is bound once at the class level. See
docs/control-plane/governed-ops-design.md and docs/control-plane/gitops-commit-standard.md.
"""

from .engine import (
    ConcurrencyConflictError,
    DeployRepoBusyError,
    GitCrud,
    ResourceNotFoundError,
    UnsafePathError,
    del_path,
    flatten,
    get_path,
    set_path,
)
from .models import Layout, ResourceClass
from .registry import (
    ResourceClassRegistry,
    UnknownResourceClassError,
    default_registry,
)
from .versioned import VersionConflictError, list_versions

__all__ = [
    "ConcurrencyConflictError",
    "DeployRepoBusyError",
    "GitCrud",
    "Layout",
    "ResourceClass",
    "ResourceClassRegistry",
    "ResourceNotFoundError",
    "UnknownResourceClassError",
    "UnsafePathError",
    "VersionConflictError",
    "list_versions",
    "default_registry",
    "del_path",
    "flatten",
    "get_path",
    "set_path",
]
