#  Project:      dfe-engine
#  File:         hunts/schedule_mode.py
#  Purpose:      The stored choice between the simple hunt schedule and the auto leveller
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""How hunts are scheduled: the simple fixed offset, or the auto leveller.

The choice lives in the deploy repo (``governance/settings/hunts.yaml``, key
``schedule_mode``), so changing it is one audited commit. The engine reads that file
and the hunt runner reads it off the checkout its hunts come from, each tick, by one
rule (:func:`read_settings`), so a change needs no restart.
"""

import reprlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from scalo.logger import logger

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.yaml_utils import yaml_load_string

CLASS = "gov_settings"
NAME = "hunts"
KEY = "schedule_mode"


class ScheduleMode(StrEnum):
    """How the hunt runner places each rate hunt inside its interval."""

    SIMPLE = "simple"
    AUTO_LEVEL = "auto_level"


@dataclass(frozen=True, slots=True)
class StoredMode:
    """The mode to run, and why the settings file was not used where it could not be."""

    mode: ScheduleMode = ScheduleMode.SIMPLE
    error: str | None = None
    unread: str | None = None
    """Why the filesystem refused the latest read, which left the rest as last read."""


_last = StoredMode()
"""The settings last read: each fault is logged once, and a checkout that has gone keeps them."""


def mode_of(doc: object) -> ScheduleMode:
    """The mode a parsed doc names: the simple schedule unless it names the leveller."""
    if isinstance(doc, Mapping) and doc.get(KEY) == ScheduleMode.AUTO_LEVEL:
        return ScheduleMode.AUTO_LEVEL
    return ScheduleMode.SIMPLE


def _fault(doc: object) -> str | None:
    """What is wrong with a parsed settings doc, None where nothing is."""
    if not isinstance(doc, Mapping):
        return f"holds {reprlib.repr(doc)}, not a mapping"
    value = doc.get(KEY, ScheduleMode.SIMPLE)
    if value in list(ScheduleMode):
        return None
    return f"names {KEY} {reprlib.repr(value)}, which is neither simple nor auto_level"


def read_settings(root: Path) -> StoredMode:
    """The mode the deploy repo checkout at *root* stores, by the rule every reader uses.

    A missing file is the simple schedule. A file that isn't YAML, holds no mapping or
    names no known mode is the simple schedule too, logged as an error. A read the
    filesystem refuses keeps the settings last read.
    """
    global _last
    stored = default_registry().get(CLASS)
    name = f"{stored.directory}/{NAME}{stored.suffix}"
    found, cause = StoredMode(), None
    try:
        # Resolved once, so a checkout swapped under a link is read whole.
        root = root.resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError("it links outside the checkout")
        doc = yaml_load_string(path.read_text(encoding="utf-8"))
        fault = _fault(doc)
        found = StoredMode(mode_of(doc), None if fault is None else f"{name} {fault}")
    except FileNotFoundError:
        if not root.is_dir():  # a checkout swapped away is not a missing file
            return _last
    except OSError as exc:  # says nothing of the content, so it must not read as broken
        if str(exc) != _last.unread:
            logger.error(
                "hunt schedule settings file not readable; the settings last read are kept",
                file=name,
                cause=str(exc),
            )
        _last = replace(_last, unread=str(exc))
        return _last
    except Exception as exc:  # a decode error, or ruamel's parser errors
        found, cause = StoredMode(error=f"{name} can't be read as YAML"), str(exc)
    if found.error and found.error != _last.error:
        logger.error(
            "hunt schedule settings file not used; hunts run on the simple schedule",
            reason=found.error,
            cause=cause,
        )
    _last = found
    return found


def stored_mode(crud: GitCrud | None) -> StoredMode:
    """The committed mode as the engine reads it, simple with no deploy repo.

    Raises:
        GitopsUnavailableError: The deploy repo is not cloned yet.
    """
    if crud is None:
        return StoredMode()
    with crud.reading():
        return read_settings(crud.repo.path)


def checkout_mode(hunt_dir: str | Path) -> Callable[[], ScheduleMode]:
    """The mode as the hunt runner reads it, from the checkout its hunt files come from.

    Args:
        hunt_dir: ``hunts.hunt_dir``.
    """
    hunts = Path(default_registry().get("hunts").directory).parts
    directory = Path(hunt_dir)
    if directory.parts[-len(hunts) :] != hunts:
        logger.warning(
            "hunts directory is not in a deploy repo checkout; hunts run on the simple schedule",
            hunt_dir=str(hunt_dir),
        )
        return lambda: ScheduleMode.SIMPLE
    root = directory.parents[len(hunts) - 1]
    return lambda: read_settings(root).mode
