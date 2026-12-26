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

from dfe_engine.fieldmap.resolver import view_mappings
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.source.models import FieldTarget, LogSource, Source, SourceView
from dfe_engine.source.reader import SourceReader

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry


def _covers(view: SourceView, category: str | None, service: str | None) -> bool:
    """Whether a source declares a rule's category or service, or has an entry for it."""
    wanted = {(category, None), (None, service), (category, service)} - {(None, None)}
    return any(
        (entry.category and entry.category.lower(), entry.service and entry.service.lower())
        in wanted
        for entry in [*_declared(view), *view.log_sources]
    )


def _declared(view: SourceView) -> list[LogSource]:
    """A source declaring a category or a service holds that one's events alone."""
    facets = [(view.category, None), (None, view.service)]
    return [LogSource(category=c, service=s, where=[]) for c, s in facets if c or s]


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

    def _standard(self) -> str:
        if self._default_standard:
            return self._default_standard
        from dfe_engine.settings import get_settings

        return get_settings().fieldmap.default_standard

    def _sigma_view(self, source: Source) -> SourceView | None:
        return source.view_for("sigma", default_standard=self._standard())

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

    def get_rule_fields(self, source_name: str) -> RuleFields:
        """How a rule reads each field of a source's table.

        Raises:
            SourceNotFoundError: Source not found in registry.
            FieldMapError: A view's ``field_map`` pin names another standard.
            FieldMapNotFoundError: The source's naming standard has no field map.
            SchemaBuildError: The source's table cannot be built from its schema.
            ValueError: The source's records land in a table it shares.
        """
        maps = self._field_map_registry
        if self._column_types is None or maps is None:
            raise ValueError("a rule's fields need the field maps and the table's column types")
        source = self._source_registry.get_source(source_name)
        if not source.owns_landing_topic:
            raise ValueError(
                f"{source_name}'s records land in the shared {source.landing_label()} table"
            )
        sigma = self._sigma_view(source) or SourceView(standard="sigma")
        standard = sigma.rule_standard or self._standard()
        view = source.view_for(standard, default_standard=self._standard())
        mapped = view_mappings(view or SourceView(standard=standard), standard, source.source, maps)
        # The sigma view holds the source's own mappings, so they place nothing.
        default = SourceView(standard=standard)
        places = view_mappings(default, standard, "", maps) if standard == "sigma" else mapped
        return RuleFields(
            self._column_types(source),
            standard=standard,
            steps=maps.rule_steps(standard),
            mapped=mapped,
            own=view_mappings(sigma, "sigma", source.source, maps, shipped=False),
            log_sources=[*_declared(sigma), *sigma.log_sources],
            places=places,
        )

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

        A rule naming no product goes to the sources that declare its category or
        service, or have their own log source entry for it.

        Args:
            product: Sigma product (e.g. 'windows', 'linux').
            category: Sigma category (e.g. 'process_creation').
            service: Sigma service (e.g. 'sysmon').

        Returns:
            List of matching Source models.
        """
        category, service = category and category.lower(), service and service.lower()
        matches: list[Source] = []
        for source in self._source_registry.get_all_sources(enabled_only=True):
            sig = self._sigma_view(source)
            if sig is None:
                continue
            if product:
                if not sig.taxonomy or sig.taxonomy.lower() != product.lower():
                    continue
            elif not _covers(sig, category, service):
                continue
            # Narrow by any facet the source declares. A None facet matches any.
            if category and sig.category and sig.category.lower() != category:
                continue
            if service and sig.service and sig.service.lower() != service:
                continue
            matches.append(source)

        return matches
