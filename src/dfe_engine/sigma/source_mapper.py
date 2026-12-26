"""Source-based Sigma field mapper.

Reads a source's sigma ``SourceView`` entry: the fields it maps, and the logsource
it serves. The view itself is built at deploy by
:mod:`dfe_engine.fieldmap.remap_view`, as for every naming standard.

Mapping precedence: the registry field maps (default + source-specific) are the
base, and the sigma view's inline ``custom_mappings`` WIN per-key over them.

Usage:
    from dfe_engine.sigma.source_mapper import SigmaSourceMapper

    mapper = SigmaSourceMapper(source_registry)
    mappings = mapper.get_field_mappings("windows_audit")
"""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.fieldmap.remap_view import remap_columns
from dfe_engine.fieldmap.resolver import view_mappings
from dfe_engine.sigma.plain_sql import Column
from dfe_engine.source.models import FieldTarget, Source, SourceView
from dfe_engine.source.reader import SourceReader

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry


_JSON_TEXT = "Nullable(String)"


def text_column(name: str, ch_type: str) -> Column:
    """How a condition reads column *name* of type *ch_type* as text.

    An IPv4 address in an IPv6 column prints as ``::ffff:192.0.2.1``, so the prefix goes.
    """
    column = quote_identifier(name)
    many = ch_type.startswith("Array(")
    inner = ch_type.removeprefix("Array(") if many else ch_type
    if "IPv6" in inner:
        printed = (
            "if(startsWith(toString({0}), '::ffff:'), substring(toString({0}), 8), toString({0}))"
        )
    elif inner.removeprefix("LowCardinality(").removeprefix("Nullable(").startswith("String"):
        printed = "{0}"
    else:
        printed = "toString({0})"
    if not many:
        return Column(printed.format(column))
    text = column if printed == "{0}" else f"arrayMap(v -> {printed.format('v')}, {column})"
    return Column(text, many=True)


class SigmaSourceMapper:
    """Maps Source definitions to Sigma field mappings and logsources."""

    def __init__(
        self,
        source_registry: SourceReader,
        field_map_registry: FieldMapRegistry | None = None,
        default_standard: str = "",
        *,
        column_types: Callable[[Source], Mapping[str, str]] | None = None,
    ) -> None:
        """Bind the mapper to the registries its mappings come from.

        Args:
            source_registry: Where sources are looked up.
            field_map_registry: Registry field maps, the base of every mapping.
            default_standard: What a view naming no standard follows. Empty takes
                the deployment's setting.
            column_types: The ClickHouse type of each column on a source's table.
        """
        self._column_types = column_types
        self._source_registry = source_registry
        self._field_map_registry = field_map_registry
        self._default_standard = default_standard

    def _sigma_view(self, source: Source) -> SourceView | None:
        default = self._default_standard
        if not default:
            from dfe_engine.settings import get_settings

            default = get_settings().fieldmap.default_standard
        return source.view_for("sigma", default_standard=default)

    def get_source(self, source_name: str) -> Source:
        """Get a Source by name from the registry."""
        return self._source_registry.get_source(source_name)

    def get_field_mappings(self, source_name: str) -> dict[str, str | FieldTarget]:
        """Sigma field -> column name or field target for a source.

        Raises:
            SourceNotFoundError: Source not found in registry.
            FieldMapError: The view's ``field_map`` pin names another standard.
        """
        source = self._source_registry.get_source(source_name)
        view = self._sigma_view(source) or SourceView(standard="sigma")
        return view_mappings(view, "sigma", source.source, self._field_map_registry)

    def get_view_columns(self, source_name: str) -> dict[str | None, Column]:
        """How a condition reads each field of a source's Sigma view.

        Raises:
            SourceNotFoundError: Source not found in registry.
            FieldMapError: The view's ``field_map`` pin names another standard.
            SchemaBuildError: The source's table cannot be built from its schema.
        """
        if self._column_types is None:
            raise ValueError("a mapper built without column types can't read a view's columns")
        source = self._source_registry.get_source(source_name)
        view = self._sigma_view(source) or SourceView(standard="sigma")
        table = self._column_types(source)
        types = dict(table) if view.include_source_columns else {}
        for column in remap_columns(
            self.get_field_mappings(source_name),
            table,
            view_name=f"{source_name}_sigma",
            include_source_columns=view.include_source_columns,
        ):
            held = table[column.source_column] if column.source_column else _JSON_TEXT
            types[column.field] = column.type or held
        return {name: text_column(name, ch_type) for name, ch_type in types.items()}

    def get_sources_for_logsource(
        self,
        product: str | None = None,
        category: str | None = None,
        service: str | None = None,
    ) -> list[Source]:
        """Find sources matching a Sigma logsource specification.

        Maps Sigma logsource fields to the source's sigma view entry:
        - product  -> sigma view taxonomy
        - category -> sigma view category (None on the source = matches any)
        - service  -> sigma view service  (None on the source = matches any)

        A source with NO sigma view has no logsource binding and never matches.
        A source is bound only when the product matches AND every logsource facet
        the source DECLARES also matches - so two same-product sources (e.g.
        windows_audit vs windows_sysmon) no longer both receive a sysmon-only
        rule. A source with no declared category/service keeps product-only
        behaviour.

        Args:
            product: Sigma product (e.g. 'windows', 'linux').
            category: Sigma category (e.g. 'process_creation').
            service: Sigma service (e.g. 'sysmon').

        Returns:
            List of matching Source models.
        """
        matches: list[Source] = []
        for source in self._source_registry.get_all_sources(enabled_only=True):
            sig = self._sigma_view(source)
            if sig is None or not (product and sig.taxonomy):
                continue
            if sig.taxonomy.lower() != product.lower():
                continue
            # Narrow by any facet the source declares. A None facet matches any.
            if category and sig.category and sig.category.lower() != category.lower():
                continue
            if service and sig.service and sig.service.lower() != service.lower():
                continue
            matches.append(source)

        return matches
