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

from typing import TYPE_CHECKING

from dfe_engine.fieldmap.resolver import view_mappings
from dfe_engine.source.models import FieldTarget, Source, SourceView
from dfe_engine.source.reader import SourceReader

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry


class SigmaSourceMapper:
    """Maps Source definitions to Sigma field mappings and logsources."""

    def __init__(
        self,
        source_registry: SourceReader,
        field_map_registry: FieldMapRegistry | None = None,
        default_standard: str = "",
    ) -> None:
        """Bind the mapper to the registries its mappings come from.

        Args:
            source_registry: Where sources are looked up.
            field_map_registry: Registry field maps, the base of every mapping.
            default_standard: What a view naming no standard follows. Empty takes
                the deployment's setting.
        """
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
