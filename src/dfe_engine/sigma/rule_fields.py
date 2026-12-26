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

from collections.abc import Mapping

from sigma.processing.pipeline import ProcessingPipeline

from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.fieldmap.remap_view import JSON_COLUMN, LIST_ITEM, json_missing, json_text
from dfe_engine.sigma.naming import Steps, leave_out_unreadable, renaming_for, unmarked
from dfe_engine.sigma.plain_sql import Column
from dfe_engine.source.models import FieldTarget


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
    ) -> None:
        """Describe the source.

        Args:
            table: The ClickHouse type of each column on the source's table.
            standard: The naming standard the source follows.
            steps: How a rule's fields are renamed to that standard, by Sigma product.
            mapped: Where each of the standard's fields is.
            own: Where this source keeps the Sigma fields it maps itself.
        """
        self._table = table
        self._standard = standard
        self._steps = steps
        self._mapped = mapped
        self._own = {name: target for name, target in own.items() if self._at(target)}

    def renaming(self, product: str | None) -> ProcessingPipeline:
        """Return the renaming for the rules of one product.

        Raises:
            UnknownMappingError: The standard doesn't cover the product.
        """
        renaming = renaming_for(self._steps, product, standard=self._standard, own=self._own)
        leave_out_unreadable(renaming, self)
        return renaming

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
