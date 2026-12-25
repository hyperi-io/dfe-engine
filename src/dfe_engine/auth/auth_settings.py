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
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.password_reviews import note_unreadable
from dfe_engine.gitcrud.engine import ResourceNotFoundError
from dfe_engine.yaml_utils import yaml_fault, yaml_load_string

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud

CLASS = "gov_settings"
NAME = "auth"

# The YAML 1.2 reader gives text for some of these unquoted, and for all of them quoted.
_SWITCH_WORDS = {
    **dict.fromkeys(("true", "yes", "on", "1"), True),
    **dict.fromkeys(("false", "no", "off", "0"), False),
}


class AuthSettingsError(RuntimeError):
    """The auth settings file in the deploy repo can't be used, for the reason the message gives."""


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


@lru_cache(maxsize=16)
def _note_unknown(key: str, reads_as: str) -> None:
    """Log a setting whose value isn't one it takes, once for each key."""
    logger.warning("An auth setting has a value it does not take", key=key, reads_as=reads_as)


def _switch(settings: dict[str, Any], key: str, *, default: bool, strict: bool, name: str) -> bool:
    """The switch *key*, or *strict* when its value isn't one it takes."""
    value = settings.get(key, default)
    known = _SWITCH_WORDS.get(str(value).lower()) if isinstance(value, int | str) else None
    if known is None:
        _note_unknown(name, str(strict).lower())
        return strict
    return known


def _parsed(doc: Any) -> RecoverySettings:
    """The settings in *doc*, an empty file's None included.

    Raises:
        ValueError: *doc* is not a mapping.
    """
    doc = {} if doc is None else doc
    if not isinstance(doc, dict):
        raise ValueError("The auth settings are not a mapping")
    section = doc.get("breakglass")
    section = {} if section is None else section
    if not isinstance(section, dict):
        _note_unknown("breakglass", "enabled: false")
        section = {"enabled": False}
    digest = section.get("password_hash", "")
    return RecoverySettings(
        breakglass_enabled=_switch(
            section, "enabled", default=True, strict=False, name="breakglass.enabled"
        ),
        breakglass_hash=digest if isinstance(digest, str) else "",
        admin_retired=_switch(
            doc, "admin_retired", default=False, strict=True, name="admin_retired"
        ),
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


def path(crud: GitCrud) -> str:
    """The settings file's path in the deploy repo."""
    cls = crud.resource_class(CLASS)
    return f"{cls.directory}/{NAME}{cls.suffix}"


def check_writable(crud: GitCrud) -> None:
    """Refuse a write to the settings file while it doesn't load, asked before anything else is written.

    Raises:
        AuthSettingsError: The file doesn't load, or a break-glass setting would replace what it has.
    """
    fault = ""
    try:
        doc = crud.get(CLASS, NAME)
    except ResourceNotFoundError:
        return
    except Exception:
        text = (crud.repo_path / path(crud)).read_text(encoding="utf-8", errors="replace")
        fault = yaml_fault(text)
    else:
        doc = {} if doc is None else doc
        if not isinstance(doc, dict):
            fault = "it is not a mapping"
        elif not isinstance(doc.get("breakglass"), dict | None):
            fault = "the value of breakglass is not a mapping"
    if fault:
        raise AuthSettingsError(f"{path(crud)} in the deploy repo can't be changed: {fault}")


def read(crud: GitCrud) -> RecoverySettings:
    """The auth settings, or while the file doesn't load, the strictest of the versions before it that do.

    Raises:
        AuthSettingsError: The file is there, and no version of it loads.
    """
    settings = current(crud)
    if settings is not None:
        return settings
    file = path(crud)
    note_unreadable(crud.repo_path, crud.repo.branch, file)
    with crud.repo.history(crud.repo.branch_heads(fetch=False)) as history:
        versions = history.nearest_that_load(file, _load)
    if not any(versions):
        raise AuthSettingsError(
            f"{file} in the deploy repo does not load, nor does any version before it"
        )
    return _strictest([version or RecoverySettings() for version in versions])
