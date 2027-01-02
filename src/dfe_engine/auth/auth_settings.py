#  Project:      dfe-engine
#  File:         auth/auth_settings.py
#  Purpose:      Read the auth settings file in the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The deploy repo's auth settings: the break-glass hash and switch, and the admin's retirement."""

from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.password_reviews import PASSWORD_STATE, note_unreadable
from dfe_engine.gitcrud.engine import ResourceNotFoundError, UnreadableResourceError
from dfe_engine.gitops.branch_history import DamagedHistoryError
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsUnavailableError
from dfe_engine.yaml_utils import yaml_fault, yaml_keeps, yaml_load_string

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud

CLASS = "gov_settings"
NAME = "auth"

# The YAML 1.2 reader gives text for some of these unquoted, and for all of them quoted.
_SWITCH_WORDS = {
    **dict.fromkeys(("true", "yes", "on", "1"), True),
    **dict.fromkeys(("false", "no", "off", "0"), False),
}
_KEYS = {"breakglass", "admin_retired", "recovery_tokens"}
_BREAKGLASS_KEYS = {"enabled", *PASSWORD_STATE}
_MOST_KEYS_LOGGED = 10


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
def _warn_once(event: str, **fields: str) -> None:
    logger.warning(event, **fields)


def _warn_unknown_value(key: str, reads_as: str) -> None:
    _warn_once("An auth setting has a value it does not take", key=key, reads_as=reads_as)


def _warn_unknown_keys(doc: dict[Any, Any], section: dict[Any, Any]) -> None:
    unknown = sorted(str(key) for key in doc.keys() - _KEYS)
    unknown += sorted(f"breakglass.{key}" for key in section.keys() - _BREAKGLASS_KEYS)
    if unknown:
        keys = ", ".join(unknown[:_MOST_KEYS_LOGGED])
        _warn_once("The auth settings have keys the engine does not know and ignores", keys=keys)


def _switch(value: Any, *, strict: bool, name: str) -> bool:
    """The switch *value* sets, or *strict* when it isn't one the switch takes."""
    known = _SWITCH_WORDS.get(str(value).lower()) if isinstance(value, int | str) else None
    if known is None:
        _warn_unknown_value(name, str(strict).lower())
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
        _warn_unknown_value("breakglass", "enabled: false")
        section = {"enabled": False}
    _warn_unknown_keys(doc, section)
    retired = doc.get("admin_retired")
    digest = section.get("password_hash", "")
    return RecoverySettings(
        breakglass_enabled=_switch(
            section.get("enabled", True), strict=False, name="breakglass.enabled"
        ),
        breakglass_hash=digest if isinstance(digest, str) else "",
        admin_retired=_switch(
            False if retired is None else retired, strict=True, name="admin_retired"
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
    except GitopsUnavailableError:
        raise
    except Exception:
        return None


def path(crud: GitCrud) -> str:
    """The settings file's path in the deploy repo."""
    cls = crud.resource_class(CLASS)
    return f"{cls.directory}/{NAME}{cls.suffix}"


def _unread_because(exc: Exception) -> str:
    """Why a read failed, in words that hold nothing from the file or the forge."""
    if isinstance(exc, GitopsRemoteError):
        return "the deploy repo's remote did not answer"
    exc = exc.__cause__ if isinstance(exc.__cause__, OSError) else exc
    return (exc.strerror if isinstance(exc, OSError) else None) or type(exc).__name__


def check_writable(crud: GitCrud) -> None:
    """Refuse a write to the settings file that couldn't keep what it has, asked before anything else is written.

    Raises:
        AuthSettingsError: The file can't be read, doesn't load or can't be written back, or
            ``breakglass`` isn't a mapping.
        GitopsUnavailableError: The deploy repo isn't cloned.
    """
    fault = ""
    try:
        doc = crud.get(CLASS, NAME)
    except ResourceNotFoundError:
        return
    except GitopsUnavailableError:
        raise
    except Exception as exc:
        if not isinstance(exc, UnreadableResourceError):
            with suppress(OSError):
                text = (crud.repo_path / path(crud)).read_text(encoding="utf-8", errors="replace")
                fault = yaml_fault(text)
        elif not isinstance(exc.__cause__, OSError):
            # Said without reading the file, which may be a link out of the repo or oversize.
            fault = str(exc).replace(path(crud), "it", 1)
        if not fault:
            raise AuthSettingsError(
                f"{path(crud)} in the deploy repo can't be read right now: {_unread_because(exc)}"
            ) from None
    else:
        if not isinstance(doc.get("breakglass"), dict | None):
            fault = "the value of breakglass is not a mapping"
        elif not yaml_keeps(doc):
            lost = [key for key, value in doc.items() if not yaml_keeps({key: value})]
            fault = (
                f"the entry {lost[0]!a} can't be written back"
                if lost
                else "it can't be written back"
            )
    if fault:
        raise AuthSettingsError(f"{path(crud)} in the deploy repo can't be changed: {fault}")


def read(crud: GitCrud) -> RecoverySettings:
    """The auth settings, or while the file doesn't load, the strictest of the versions before it that do.

    Raises:
        AuthSettingsError: The file is there, and no version of it loads or one on the way back
            is damaged.
        GitopsUnavailableError: The deploy repo isn't cloned.
    """
    settings = current(crud)
    if settings is not None:
        return settings
    file = path(crud)
    note_unreadable(crud.repo_path, crud.repo.branch, file)
    with crud.repo.history(crud.repo.branch_heads(fetch=False)) as history:
        try:
            versions = history.nearest_that_load(file, _load)
        except DamagedHistoryError as exc:
            raise AuthSettingsError(str(exc)) from exc
    if not any(versions):
        raise AuthSettingsError(
            f"{file} in the deploy repo does not load, nor does any version before it"
        )
    return _strictest([version or RecoverySettings() for version in versions])
