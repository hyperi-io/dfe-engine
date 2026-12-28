#  Project:      dfe-engine
#  File:         source/reader.py
#  Purpose:      The read surface the routing compilers take of the source definitions
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The reads a compiler makes of the source definitions.

:class:`~dfe_engine.source.registry.SourceRegistry` serves them, and so does any
reader that holds the same definitions. The ingest rules live beside the sources,
so the reader that holds them serves those too.
"""

from collections.abc import Collection
from typing import TYPE_CHECKING, Protocol

from dfe_engine.source.models import Source
from dfe_engine.source.registry import SourceUnreadableError

if TYPE_CHECKING:
    from dfe_engine.ingest.models import IngestRules


class SourceReader(Protocol):
    """Reads source definitions by name, or all of them by state, and the ingest rules beside them."""

    def ingest_rules(self) -> IngestRules:
        """Return the rule order, compatibility profiles and default bindings the sources compile with."""
        ...

    def get_source(self, source_name: str, /) -> Source:
        """Return the source named *source_name*, raising SourceNotFoundError when there is none."""
        ...

    def get_all_sources(
        self, enabled_only: bool = False, *, states: Collection[str] | None = None
    ) -> list[Source]:
        """Return every source, or only those in *states*, or only enabled ones."""
        ...


class SourceSnapshot:
    """A reader that reads each source from another once, for a pass that compiles many times.

    The sources named in *without* are left out of its lists, and can't be read by name.

    Every call returns its own copy, as the registry does. A source saved after the
    first read of it is not seen, so a snapshot lives no longer than one pass.
    """

    def __init__(self, reader: SourceReader, *, without: Collection[str] = ()) -> None:
        self._reader = reader
        self._without = without
        self._all: list[Source] | None = None
        self._by_name: dict[str, Source] = {}

    def ingest_rules(self) -> IngestRules:
        """Return the wrapped reader's ingest rules."""
        return self._reader.ingest_rules()

    def get_source(self, source_name: str, /) -> Source:
        """Return the source as the wrapped reader first returned it, raising as it raises."""
        if source_name in self._without:
            raise SourceUnreadableError(source_name, "it isn't ready")
        source = self._by_name.get(source_name)
        if source is None:
            source = self._by_name[source_name] = self._reader.get_source(source_name)
        return source.model_copy(deep=True)

    def get_all_sources(
        self, enabled_only: bool = False, *, states: Collection[str] | None = None
    ) -> list[Source]:
        """Return every source the wrapped reader held, filtered as the registry filters them.

        *states* wins over *enabled_only*.
        """
        if self._all is None:
            stored = self._reader.get_all_sources()
            self._all = [s for s in stored if s.source not in self._without]
        if states is not None:
            picked = [s for s in self._all if s.state in states]
        elif enabled_only:
            picked = [s for s in self._all if s.enabled]
        else:
            picked = self._all
        return [s.model_copy(deep=True) for s in picked]
