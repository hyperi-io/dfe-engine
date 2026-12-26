#  Project:      dfe-engine
#  File:         sigma/rule_fields.py
#  Purpose:      Where a source keeps the fields a Sigma rule names
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Find a Sigma rule's fields on a source's table.

A rule's fields are renamed to the naming standard the source follows. The first of these
that has the name is read:

1. what the source maps itself, which is not renamed at all
2. the column or ``_json`` path the standard's field map gives
3. a column of that name, or of that name with its dots as underscores
4. the same path inside ``_json``

Only a table without ``_json`` can say that a field is missing.
"""

from collections.abc import Mapping, Sequence

from sigma.processing.pipeline import ProcessingPipeline
from sigma.rule import SigmaLogSource

from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.fieldmap.remap_view import JSON_COLUMN, LIST_ITEM, json_missing, json_text
from dfe_engine.sigma.condition import Node
from dfe_engine.sigma.log_source import log_source_test
from dfe_engine.sigma.naming import (
    Steps,
    drop_added_tests,
    log_sources_for,
    marked,
    renaming_for,
    unmarked,
)
from dfe_engine.sigma.plain_sql import Column
from dfe_engine.source.models import FieldTarget, LogSource


def text_column(name: str, ch_type: str) -> Column:
    """How a condition reads column *name* of type *ch_type* as text.

    An IPv4 address in an IPv6 column prints as ``::ffff:192.0.2.1``, so it is read without
    the prefix.
    """
    column = quote_identifier(name)
    many = ch_type.startswith("Array(")
    inner = ch_type.removeprefix("Array(") if many else ch_type
    if "IPv6" in inner:
        printed = (
            "if(isIPv4String(substring(toString({0}), 8)), substring(toString({0}), 8), "
            "toString({0}))"
        )
    elif inner.removeprefix("LowCardinality(").removeprefix("Nullable(").startswith("String"):
        printed = "{0}"
    else:
        printed = "toString({0})"
    if not many:
        return Column(printed.format(column))
    text = column if printed == "{0}" else f"arrayMap(v -> {printed.format('v')}, {column})"
    return Column(text, many=True)


def _item(column: Column, position: int) -> Column | None:
    """How a condition reads one item of a list column, or None where it isn't a list."""
    if not column.many:
        return None
    return Column(f"arrayElementOrNull({column.text}, {position + 1})")


class RuleFields:
    """The fields of one source, by the name a rule has for them once renamed."""

    def __init__(
        self,
        table: Mapping[str, str],
        *,
        standard: str,
        steps: Mapping[str, Steps],
        mapped: Mapping[str, str | FieldTarget],
        own: Mapping[str, str | FieldTarget],
        log_sources: Sequence[LogSource] = (),
    ) -> None:
        """Describe the source.

        Args:
            table: The ClickHouse type of each column on the source's table.
            standard: The naming standard the source follows.
            steps: How a rule's fields are renamed to that standard, by Sigma product.
            mapped: Where each of the standard's fields is.
            own: Where this source keeps the Sigma fields it maps itself.
            log_sources: The source's log source entries, which replace the standard's.
        """
        self._table = table
        self._standard = standard
        self._steps = steps
        self._mapped = mapped
        self._own = {name: target for name, target in own.items() if self._at(target)}
        self._log_sources = log_sources

    def renaming(self, logsource: SigmaLogSource) -> ProcessingPipeline:
        """Return the renaming for the rules of one log source.

        Raises:
            UnknownMappingError: The standard doesn't cover the product.
        """
        renaming = renaming_for(
            self._steps,
            logsource.product,
            standard=self._standard,
            own=self._own,
            fields=self,
            # A standard's field the source lacks is read under the rule's own name.
            as_written={name for name, target in self._mapped.items() if not self._at(target)},
        )
        if logsource.category or logsource.service:
            drop_added_tests(renaming)
        return renaming

    def log_source(self, logsource: SigmaLogSource) -> Node:
        """Return the test of which events *logsource* means on this source.

        Raises:
            UnboundLogSourceError: No entry says, or the source lacks a field one tests.
        """
        entries = [*log_sources_for(self._steps, logsource.product), *self._log_sources]
        return log_source_test(entries, logsource, self, read=self._as_mapped)

    def _as_mapped(self, name: str) -> str:
        """Return the name that reads a field the source maps itself through its mapping."""
        return marked(name) if name in self._own else name

    def __contains__(self, name: object) -> bool:
        """Whether the source has the field. No table holds the whole event's text (None)."""
        return isinstance(name, str) and self._find(name) is not None

    def __getitem__(self, name: str | None) -> Column:
        """Return how to read a field the source has."""
        found = None if name is None else self._find(name)
        if found is None:
            raise KeyError(name)
        return found

    def _find(self, name: str) -> Column | None:
        if (sigma_name := unmarked(name)) in self._own:
            return self._at(self._own[sigma_name])
        if name in self._mapped and (found := self._at(self._mapped[name])):
            return found
        item = LIST_ITEM.fullmatch(name)
        plain, position = (item["name"], int(item["item"])) if item else (name, None)
        if item and plain in self._mapped:
            if found := self._at(self._mapped[plain], position):
                return found
        for column in (plain, plain.replace(".", "_")):
            if column in self._table:
                return self._column(column, position)
        return self._inside(name)

    def _at(self, target: str | FieldTarget, position: int | None = None) -> Column | None:
        if isinstance(target, str):
            target = FieldTarget(column=target)
        if target.column and target.column in self._table:
            return self._column(target.column, position)
        if not target.json_path:
            return None
        item = "" if position is None else f"[{position}]"
        return self._inside(f"{target.json_path}{item}")

    def _column(self, name: str, position: int | None) -> Column | None:
        found = text_column(name, self._table[name])
        return found if position is None else _item(found, position)

    def _inside(self, path: str) -> Column | None:
        if JSON_COLUMN not in self._table:
            return None
        return Column(json_text(path), missing=json_missing(path))
