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

1. what the source maps itself somewhere the standard doesn't, which is not renamed at all
2. the column or ``_json`` path the standard's field map gives
3. a column of that name, or of that name with its dots as underscores
4. the same path inside ``_json``

Only a table without ``_json`` can say that a field is missing.

A standard refuses a value its events lose. A field the source maps itself is still tested
for one, unless its column is where the standard's field map puts the field.
"""

from collections.abc import Iterable, Mapping, Sequence

from sigma.exceptions import SigmaError
from sigma.processing.pipeline import ProcessingPipeline
from sigma.rule import SigmaLogSource

from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.fieldmap.remap_view import JSON_COLUMN, LIST_ITEM, json_missing, json_text
from dfe_engine.sigma.log_source import log_source_test
from dfe_engine.sigma.naming import (
    Steps,
    UnknownMappingError,
    domain_fields,
    log_sources_for,
    marked,
    renamed_to,
    renaming_for,
    unmarked,
    values_fields,
)
from dfe_engine.sigma.nodes import Node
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


def _facets(logsource: SigmaLogSource) -> tuple[str | None, ...]:
    return logsource.category, logsource.product, logsource.service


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
        places: Mapping[str, str | FieldTarget] | None = None,
    ) -> None:
        """Describe the source.

        Args:
            table: The ClickHouse type of each column on the source's table.
            standard: The naming standard the source follows.
            steps: How a rule's fields are renamed to that standard, by Sigma product.
            mapped: Where each of the standard's fields is.
            own: Where this source keeps the Sigma fields it maps itself.
            log_sources: The source's log source entries, which replace the standard's.
            places: Where the standard's map puts its fields, where *mapped* also holds
                the source's own.
        """
        # The table column behind each way a field has been read, by its SQL.
        self._reads: dict[str, str] = {}
        self._table = table
        self._standard = standard
        self._steps = steps
        self._places = mapped if places is None else places
        # A target the source lacks leaves the standard's own place for the field.
        self._mapped = {
            **self._places,
            **{name: target for name, target in mapped.items() if self._at(target)},
        }
        self._own = {name: target for name, target in own.items() if self._at(target)}
        self._log_sources = log_sources
        self._names: dict[tuple[str | None, ...], dict[str, list[str]]] = {}
        self._unplaced: set[tuple[tuple[str | None, ...], str]] = set()
        self._split: dict[tuple[str | None, ...], dict[str, str | None]] = {}

    def columns_behind(self, texts: Iterable[str]) -> frozenset[str]:
        """Return the table columns that the fields read as *texts* come from."""
        return frozenset(self._reads[text] for text in texts)

    def renaming(self, logsource: SigmaLogSource) -> ProcessingPipeline:
        """Return the renaming for the rules of one log source.

        Raises:
            UnknownMappingError: The standard doesn't cover the product.
        """
        names = self._renamed(logsource)
        # A field no step renames and the map doesn't place is read as the rule writes it.
        as_written = {
            field
            for field in values_fields(self._steps, logsource.product)
            if names[field] == [field]
            and not (field in self._places and self._at(self._places[field]))
        }
        return renaming_for(
            self._steps,
            logsource.product,
            standard=self._standard,
            own=self._moved(logsource),
            fields=self,
            as_written=as_written,
            holds=self._holds(logsource),
            domains=self._domains(logsource),
        )

    def log_source(self, logsource: SigmaLogSource) -> tuple[Node, set[str]]:
        """Return the test of which events *logsource* means on this source.

        Returns:
            The test, and the fields of the alternatives left out of it.

        Raises:
            UnboundLogSourceError: No entry says, or the source lacks a field one tests.
        """
        names = self._renamed(logsource)
        # An entry names the standard's fields, which the source may map by the Sigma name.
        through = {
            name: field for field in self._moved(logsource) for name in [field, *names[field]]
        }
        return log_source_test(
            log_sources_for(self._steps, logsource.product),
            self._log_sources,
            logsource,
            self,
            read=lambda name: marked(through[name]) if name in through else name,
        )

    def _renamed(self, logsource: SigmaLogSource) -> dict[str, list[str]]:
        """Return the standard's names for the fields mapped here or given other values."""
        key = _facets(logsource)
        if key not in self._names:
            fields = sorted({*self._own, *values_fields(self._steps, logsource.product)})
            self._names[key] = self._names_of(logsource, fields) if fields else {}
        return self._names[key]

    def _names_of(self, logsource: SigmaLogSource, fields: list[str]) -> dict[str, list[str]]:
        """Rename *fields* together, or one at a time where the standard refuses one of them."""
        try:
            return renamed_to(self._steps, logsource, fields, standard=self._standard)
        except UnknownMappingError:
            raise
        except SigmaError:
            if len(fields) == 1:
                self._unplaced.add((_facets(logsource), fields[0]))
                return {fields[0]: fields}
            return {name: self._names_of(logsource, [name])[name] for name in fields}

    def _domains(self, logsource: SigmaLogSource) -> dict[str, str | None]:
        """Return the fields split into a domain and a name, each with its domain's, if any."""
        key = _facets(logsource)
        if key not in self._split:
            split = domain_fields(self._steps, logsource.product)
            self._split[key] = {field: self._place(at, logsource) for field, at in split.items()}
        return self._split[key]

    def _place(self, field: str, logsource: SigmaLogSource) -> str | None:
        """Name a Sigma field as a renamed rule does, or None where no mapping places it."""
        if field in self._own:
            return marked(field)
        if field in self._places:
            return field
        try:
            names = renamed_to(self._steps, logsource, [field], standard=self._standard)
        except SigmaError:
            # A package may fail a rule for a field its standard doesn't have.
            return None
        return field if names[field] != [field] else None

    def _moved(self, logsource: SigmaLogSource) -> list[str]:
        """Return the fields the source keeps where the standard doesn't put them."""
        names = self._renamed(logsource)
        key = _facets(logsource)
        # A field the standard refused is moved whatever column the source gives it.
        return [
            field
            for field, target in self._own.items()
            if (key, field) in self._unplaced
            or self._at(target) not in [self._read(name, self._places) for name in names[field]]
        ]

    def _holds(self, logsource: SigmaLogSource) -> set[str]:
        """Return the fields the source says it has somewhere the standard's map doesn't."""
        names = self._renamed(logsource)
        return {
            field
            for field, target in self._own.items()
            if self._at(target)
            not in [self._at(self._places[name]) for name in names[field] if name in self._places]
        }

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
        return self._read(name, self._mapped)

    def _read(self, name: str, places: Mapping[str, str | FieldTarget]) -> Column | None:
        """Read a field where *places* puts it, else under its own name."""
        if name in places and (found := self._at(places[name])):
            return found
        item = LIST_ITEM.fullmatch(name)
        plain, position = (item["name"], int(item["item"])) if item else (name, None)
        if item and plain in places:
            if found := self._at(places[plain], position):
                return found
        for column in (plain, plain.replace(".", "_")):
            # A column that holds no list may come from one in the event.
            if column in self._table and (found := self._column(column, position)):
                return found
        return self._inside(name)

    def _at(self, target: str | FieldTarget, position: int | None = None) -> Column | None:
        if isinstance(target, str):
            if not target.strip():
                return None
            target = FieldTarget(column=target)
        if target.column and target.column in self._table:
            if found := self._column(target.column, position):
                return found
        if not target.json_path:
            return None
        item = "" if position is None else f"[{position}]"
        return self._inside(f"{target.json_path}{item}")

    def _column(self, name: str, position: int | None) -> Column | None:
        found = text_column(name, self._table[name])
        if position is not None:
            found = _item(found, position)
        if found is not None:
            self._reads[found.text] = name
        return found

    def _inside(self, path: str) -> Column | None:
        # A name or a mapping may hold what no JSON path can spell.
        if JSON_COLUMN not in self._table or not path.strip() or "`" in path:
            return None
        found = Column(json_text(path), missing=json_missing(path))
        self._reads[found.text] = JSON_COLUMN
        return found
