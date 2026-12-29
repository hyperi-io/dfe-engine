#  Project:      dfe-engine
#  File:         derived_files.py
#  Purpose:      Keep what was worked out from a file while its bytes stay the same
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Bytes are compared, so neither a clock nor an inode is trusted and no write invalidates."""

import threading
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Unreadable:
    """Why a file gives no value."""

    reason: str


class DerivedFiles:
    """The last value each kind of derivation got from each file."""

    def __init__(self) -> None:
        self._kinds: dict[Hashable, dict[str, tuple[bytes, Any]]] = {}
        # One caller derives a kind at a time, so the next takes its values.
        self._deriving: dict[Hashable, threading.Lock] = {}

    def values[T](
        self,
        kind: Hashable,
        files: Iterable[tuple[str, bytes | Unreadable]],
        derive: Callable[[str, bytes], T],
    ) -> dict[str, T | Unreadable]:
        """Return the value of each of *files*, by name.

        Args:
            kind: What *derive* works out. A name not among *files* is forgotten for it.
            files: Each file's name, and its bytes or why it has none.
            derive: Called for a file whose bytes aren't the ones kept.
        """
        with self._deriving.setdefault(kind, threading.Lock()):
            kept = self._kinds.get(kind, {})
            seen: dict[str, tuple[bytes, Any]] = {}
            found: dict[str, Any] = {}
            for name, raw in files:
                if isinstance(raw, Unreadable):
                    found[name] = raw
                    continue
                held = kept.get(name)
                if held is None or held[0] != raw:
                    held = (raw, derive(name, raw))
                seen[name] = held
                found[name] = held[1]
            self._kinds[kind] = seen
        return found
