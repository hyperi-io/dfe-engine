#  Project:      dfe-engine
#  File:         auth/auth_settings.py
#  Purpose:      Read the auth settings file in the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The deploy repo's auth settings: the break-glass hash and switch, and the admin's retirement."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from dfe_engine.auth.password_reviews import note_unreadable
from dfe_engine.gitcrud.engine import ResourceNotFoundError
from dfe_engine.yaml_utils import yaml_load_string

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud

CLASS = "gov_settings"
NAME = "auth"

# The YAML 1.2 reader gives text for some of these unquoted, and for all of them quoted.
_SWITCH_WORDS = {"true": True, "yes": True, "on": True, "false": False, "no": False, "off": False}


class AuthSettingsError(RuntimeError):
    """No version of the auth settings file on the tracked branch loads."""


@dataclass(frozen=True, slots=True)
class RecoverySettings:
    """What the auth settings file says, with the default for each setting it leaves out.

    Attributes:
        breakglass_enabled: Whether the break-glass account may sign in.
        breakglass_hash: The break-glass password's hash, empty when there is none.
        admin_retired: Whether the bootstrap admin is retired.
    """

    breakglass_enabled: bool = True
    breakglass_hash: str = ""
    admin_retired: bool = False


def _switch(settings: dict[str, Any], key: str, default: bool) -> bool:
    value = settings.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in _SWITCH_WORDS:
        return _SWITCH_WORDS[value.lower()]
    raise ValueError(f"{key} is not a switch")


def _parsed(doc: Any) -> RecoverySettings:
    """The settings in *doc*, an empty file's None included.

    Raises:
        ValueError: *doc* or its break-glass section is not a mapping, or a switch is not a boolean or one of its words.
    """
    doc = {} if doc is None else doc
    if not isinstance(doc, dict):
        raise ValueError("The auth settings are not a mapping")
    section = doc.get("breakglass")
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise ValueError("The break-glass settings are not a mapping")
    digest = section.get("password_hash", "")
    return RecoverySettings(
        breakglass_enabled=_switch(section, "enabled", True),
        breakglass_hash=digest if isinstance(digest, str) else "",
        admin_retired=_switch(doc, "admin_retired", False),
    )


def _load(content: str) -> RecoverySettings | None:
    try:
        return _parsed(yaml_load_string(content))
    except Exception:
        return None


def _strictest(versions: Sequence[RecoverySettings]) -> RecoverySettings:
    """What *versions* all allow: off or retired where one says so, and a hash they share."""
    hashes = {version.breakglass_hash for version in versions}
    return RecoverySettings(
        breakglass_enabled=all(version.breakglass_enabled for version in versions),
        breakglass_hash=hashes.pop() if len(hashes) == 1 else "",
        admin_retired=any(version.admin_retired for version in versions),
    )


def current(crud: GitCrud) -> RecoverySettings | None:
    """The settings file as it is, the defaults when there is none, or None when it doesn't load."""
    try:
        return _parsed(crud.get(CLASS, NAME))
    except ResourceNotFoundError:
        return RecoverySettings()
    except Exception:
        return None


def read(crud: GitCrud) -> RecoverySettings:
    """The auth settings, or while the file doesn't load, the strictest of the versions before it that do.

    Raises:
        AuthSettingsError: The file is there, and no version of it loads.
    """
    settings = current(crud)
    if settings is not None:
        return settings
    cls = crud.resource_class(CLASS)
    path = f"{cls.directory}/{NAME}{cls.suffix}"
    note_unreadable(crud.repo_path, crud.repo.branch, path)
    with crud.repo.history(crud.repo.branch_heads(fetch=False)) as history:
        versions = history.nearest_that_load(path, _load)
    if not any(versions):
        raise AuthSettingsError(
            f"{path} in the deploy repo does not load, nor does any version before it"
        )
    return _strictest([version or RecoverySettings() for version in versions])
