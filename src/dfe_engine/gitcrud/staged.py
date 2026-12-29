#  Project:      dfe-engine
#  File:         gitcrud/staged.py
#  Purpose:      Read the deploy repo as a change not yet committed would leave it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A deploy repo with a change staged over it, for checks that read through a GitCrud.

A change of several resources is checked as a whole before any of it is committed: a
rule on a source the same change adds is only valid once that source is there.
"""

import builtins
import copy
from typing import Any, override

from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.models import ResourceClass
from dfe_engine.yaml_utils import yaml_dump_string, yaml_load_string


class StagedCrud(GitCrud):
    """A read-only view of *crud* with staged writes and deletes laid over it.

    Attributes:
        base_revision: The head the view was taken at, which the commit is made against.
    """

    def __init__(self, crud: GitCrud) -> None:
        self._repo = crud.repo
        self._registry = crud.registry
        self._staged: dict[tuple[str, str], dict[str, Any] | None] = {}
        self.base_revision = crud.head_revision()

    def stage(self, cls_name: str, name: str, doc: dict[str, Any]) -> dict[str, Any]:
        """Lay a write over the view.

        Returns:
            The doc as it reads back once committed.

        Raises:
            Exception: Whatever the class's own check raises for a doc its reader refuses.
        """
        self.check(cls_name, name, doc)
        stored = yaml_load_string(yaml_dump_string(doc))
        self._staged[cls_name, name] = stored
        return copy.deepcopy(stored)

    def unstage(self, cls_name: str, name: str) -> None:
        """Lay a delete over the view.

        Raises:
            Exception: Whatever the class's own check raises for a delete it refuses.
        """
        self.check_delete(cls_name, name)
        self._staged[cls_name, name] = None

    def find(self, cls_name: str, name: str) -> dict[str, Any] | None:
        """Return the doc, or None when the view has none."""
        try:
            return self.get(cls_name, name)
        except ResourceNotFoundError:
            return None

    @override
    def list(self, cls_name: str) -> builtins.list[str]:
        names = set(super().list(cls_name))
        for (cls, name), doc in self._staged.items():
            if cls == cls_name:
                (names.discard if doc is None else names.add)(name)
        return sorted(names)

    @override
    def _read_doc(self, cls: ResourceClass, name: str) -> dict:
        if (cls.name, name) not in self._staged:
            return super()._read_doc(cls, name)
        doc = self._staged[cls.name, name]
        if doc is None:
            raise ResourceNotFoundError(self._rel(cls, name))
        return copy.deepcopy(doc)

    @override
    def _publish(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("a staged view is never written through: commit with the GitCrud under it")
