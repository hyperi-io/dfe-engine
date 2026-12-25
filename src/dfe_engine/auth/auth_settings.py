#  Project:      dfe-engine
#  File:         auth/auth_settings.py
#  Purpose:      Read the auth settings file in the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The deploy repo's auth settings: the break-glass hash and switch, and the admin's retirement."""

from typing import TYPE_CHECKING, Any

from dfe_engine.auth.password_reviews import note_unreadable
from dfe_engine.gitcrud.engine import ResourceNotFoundError
from dfe_engine.yaml_utils import yaml_load_string

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud

CLASS = "gov_settings"
NAME = "auth"


class AuthSettingsError(RuntimeError):
    """No version of the auth settings file on the tracked branch loads."""


def _usable(doc: Any) -> dict[str, Any] | None:
    """*doc* when it is a settings mapping, an empty file's None included."""
    doc = {} if doc is None else doc
    if not isinstance(doc, dict):
        return None
    section = doc.get("breakglass")
    return doc if section is None or isinstance(section, dict) else None


def _load(content: str) -> dict[str, Any] | None:
    try:
        return _usable(yaml_load_string(content))
    except Exception:
        return None


def current(crud: GitCrud) -> dict[str, Any] | None:
    """The settings file as it is, empty when there is none, or None when it doesn't load."""
    try:
        return _usable(crud.get(CLASS, NAME))
    except ResourceNotFoundError:
        return {}
    except Exception:
        return None


def read(crud: GitCrud) -> dict[str, Any]:
    """The auth settings, from the newest version on the tracked branch that loads.

    Raises:
        AuthSettingsError: The file is there, and no version of it loads.
    """
    doc = current(crud)
    if doc is not None:
        return doc
    cls = crud.resource_class(CLASS)
    path = f"{cls.directory}/{NAME}{cls.suffix}"
    note_unreadable(crud.repo_path, crud.repo.branch, path)
    with crud.repo.history(crud.repo.branch_heads(fetch=False)) as history:
        doc = history.newest_that_loads(path, _load)
    if doc is None:
        raise AuthSettingsError(
            f"{path} in the deploy repo does not load, nor does any version before it"
        )
    return doc
