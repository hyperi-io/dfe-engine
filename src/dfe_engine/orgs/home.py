#  Project:      dfe-engine
#  File:         orgs/home.py
#  Purpose:      Which registered org is the deployment's own
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Which registered org is the deployment's own ("your org"), the one root accounts are bound to."""

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ruamel.yaml.error import YAMLError

from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ResourceNotFoundError
from dfe_engine.yaml_utils import yaml_dump, yaml_load

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud

CLASS = "gov_settings"
KEY = "name"
NAME = "organisation"
# With gitops off the doc keeps the deploy repo's path, under the config directory.
PLAIN_FILE = Path("governance") / "settings" / f"{NAME}.yaml"


class HomeOrgStore:
    """Your org's name, in the deploy repo's ``governance/settings/organisation.yaml``, else that path under the config directory."""

    def __init__(self, *, config_dir: Path, crud: GitCrud | None) -> None:
        self._crud = crud
        self._known: str | None = None
        self._path = config_dir / PLAIN_FILE

    def _doc(self) -> object:
        """The stored doc, an empty mapping when there is none."""
        # A parse or read failure is a doc holding no name, as the callers of get expect.
        try:
            if self._crud is not None:
                try:
                    return self._crud.get(cls_name=CLASS, name=NAME)
                except ResourceNotFoundError:
                    return {}
            if not (self._path.is_file()):
                return {}
            return yaml_load(source=self._path) or {}
        except (OSError, YAMLError) as exc:
            raise ValueError(
                f"The your-organisation doc can't be read: {type(exc).__name__}"
            ) from exc

    def get(self) -> str | None:
        """Your org's name, None when none is set. Raises ``ValueError`` when the doc holds anything but a name."""
        doc = self._doc()
        if not (isinstance(doc, dict)):
            raise ValueError(f"The your-organisation doc is {doc!r}, not a mapping")
        value = doc.get(KEY)
        if value is None:
            self._known = None
            return None
        if (not (isinstance(value, str))) or (not (value)):
            raise ValueError(f"The your-organisation doc names {value!r}, not an org")
        self._known = value
        return value

    @property
    def known(self) -> str | None:
        """Your org's name as this replica last read or wrote it, without reading the doc again."""
        return self._known

    def revision(self) -> str | None:
        """The deploy repo revision to read the doc at, None with gitops off."""
        return self._crud.head_revision() if self._crud is not None else None

    def retry_on_conflict[T](self, attempt: Callable[[], T]) -> T:
        """Run *attempt* again while another write lands between its read and its ``set``."""
        return attempt() if self._crud is None else self._crud.retry_on_conflict(attempt)

    def set(self, *, actor: str, name: str, base_revision: str | None = None) -> None:
        """Name *name* as your org: a direct commit to the deploy repo, else the plain file.

        The doc is replaced whole, so one that can't be read doesn't stop the write.

        Raises:
            ConcurrencyConflictError: The deploy repo moved off *base_revision*.
        """
        if self._crud is None:
            self._path.parent.mkdir(exist_ok=True, parents=True)
            yaml_dump(data={KEY: name}, dest=self._path)
            self._known = name
            return
        context = CommitContext(
            actor=actor, ctype="cfg", scope=NAME, summary=f"your organisation {name}"
        )
        self._crud.put(
            actor=actor,
            base_revision=base_revision,
            cls_name=CLASS,
            doc={KEY: name},
            message=build_message(context),
            name=NAME,
        )
        self._known = name
