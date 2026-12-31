#  Project:      dfe-engine
#  File:         gitcrud/models.py
#  Purpose:      Resource-class descriptors for the generic git-native CRUD engine
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Descriptors for Governed Ops resource classes.

A ResourceClass says WHERE a class of resources lives (repo-relative directory +
file suffix), HOW one is laid out on disk, and the RBAC action prefix that governs
it. The generic engine handles every class uniformly, and authz is bound once at
the class level - never per file or per field (see docs/architecture.md, "Governed
Ops").
"""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

MAX_TUNING_BYTES = 64 * 1024
"""The most a rule tuning's file may hold."""


class Layout(StrEnum):
    """How one resource of a class is laid out in the repo."""

    FILE = "file"
    """One YAML document, one file. The default, and right for structured config:
    the fields ARE the resource, so a single doc keeps them consistent by
    construction and gives one conflict domain per write."""

    BUNDLE = "bundle"
    """A directory per resource: a YAML manifest plus payload files beside it.

    For resources carrying opaque authored CONTENT - bytes some tool other than
    the engine parses. Keeping content out of the manifest means a real diff of
    the real language, tooling that works on a real path with a real extension,
    a read cost per file rather than per history, and no YAML emitter anywhere
    near the bytes.
    """


@dataclass(frozen=True)
class ResourceClass:
    """One Governed Ops CRUD class.

    name        logical class name, e.g. "helmvars", "hunts", "governance".
    directory   repo-relative directory holding the class's resources.
    rbac_prefix RBAC action prefix. Defaults to ``name``. Grants are bound here,
                e.g. ``helmvars:write`` covers every file in the class.
    suffix      file extension for a FILE-layout resource (".yaml").
    versioned   opt-in: the class's docs carry a per-artifact version envelope
                ({current, versions, draft, ...}), read by ``gitcrud.versioned``. A dial
                class (helmvars, actions) is unversioned - the git log is enough.
    layout      FILE (one doc, one file) or BUNDLE (a directory per resource).
    manifest    BUNDLE only: the manifest filename inside a resource's directory.
    nested      opt-in: a name may carry ``/`` segments, so the class's resources
                live in a tree (``beats/filebeat_auth``). Every segment still goes
                through the same name rule. Only the separator is permitted.
    check       opt-in: called with a resource's name and doc on every write of
                the class, and raises to refuse a doc its reader would refuse.
    repo_check  opt-in: as ``check``, with the deploy repo being written first, for
                a refusal that reads the resource's siblings.
    max_bytes   opt-in: the most a file may hold, checked before it is parsed and
                before one is written.
    publish_check  opt-in: called with the deploy repo, the files a write puts and the
                paths it removes, under the writer lock on the tree the write goes onto,
                and raises to refuse it.
    """

    name: str
    directory: str
    rbac_prefix: str = ""
    suffix: str = ".yaml"
    versioned: bool = False
    layout: Layout = Layout.FILE
    max_bytes: int | None = None
    manifest: str = "manifest.yaml"
    nested: bool = False
    check: Callable[[str, dict], None] | None = field(default=None, compare=False)
    repo_check: Callable[[Any, str, dict], None] | None = field(default=None, compare=False)
    delete_check: Callable[[Any, str], None] | None = field(default=None, compare=False)
    hold: Callable[[], AbstractContextManager[Any]] | None = field(default=None, compare=False)
    publish_check: Callable[[Any, Mapping[str, str | bytes], list[str]], None] | None = field(
        default=None, compare=False
    )

    @property
    def is_bundle(self) -> bool:
        """Whether this class stores each resource in the bundle layout."""
        return self.layout is Layout.BUNDLE

    def action(self, verb: str) -> str:
        """RBAC action string for a verb, e.g. ``helmvars:write``."""
        return f"{self.rbac_prefix or self.name}:{verb}"
