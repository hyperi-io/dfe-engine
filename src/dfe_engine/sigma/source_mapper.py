"""A source's sigma view: the log sources it serves and how a rule reads its fields.

The view itself is built at deploy by :mod:`dfe_engine.fieldmap.remap_view`, as for every
naming standard. The registry field maps are the base of every mapping, and the sigma
view's ``custom_mappings`` win over them key by key.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from dfe_engine.fieldmap.resolver import view_mappings
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.source.models import LogSource, Source, SourceView

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry


def _facet(value: str | None) -> str | None:
    """A log source facet in lower case, an empty one read as unset."""
    return value.lower() if value else None


def _covers(view: SourceView, category: str | None, service: str | None) -> bool:
    """Whether a source declares a rule's category or service, or has an entry for it."""
    wanted = {(category, None), (None, service), (category, service)} - {(None, None)}
    return any(
        (_facet(entry.category), _facet(entry.service)) in wanted
        for entry in [*_declared(view), *view.log_sources]
    )


def _declared(view: SourceView) -> list[LogSource]:
    """A source declaring a category or a service holds that one's events alone."""
    facets = [(view.category, None), (None, view.service)]
    return [LogSource(category=c, service=s, where=[]) for c, s in facets if c or s]


def serves(
    view: SourceView, *, product: str | None, category: str | None, service: str | None
) -> bool:
    """Whether a source with this sigma view takes the rules of a log source.

    The product matches, and so does every category or service the source declares. A rule
    naming no product goes to a source that declares its category or service, or has an
    entry of its own for it.
    """
    category, service = _facet(category), _facet(service)
    if product:
        if not view.taxonomy or view.taxonomy.lower() != product.lower():
            return False
    elif not _covers(view, category, service):
        return False
    if category and view.category and view.category.lower() != category:
        return False
    return not (service and view.service and view.service.lower() != service)


def rule_fields(
    source: Source,
    *,
    column_types: Mapping[str, str],
    field_maps: FieldMapRegistry,
    default_standard: str,
) -> RuleFields:
    """How a rule reads each field of a source's table.

    Raises:
        FieldMapError: A view's ``field_map`` pin names another standard.
        FieldMapNotFoundError: The source's naming standard has no field map.
        ValueError: The source's records land in a table it shares.
    """
    if not source.owns_landing_topic:
        raise ValueError(
            f"{source.source}'s records land in the shared {source.landing_label()} table"
        )
    sigma = source.view_for("sigma", default_standard=default_standard) or SourceView(
        standard="sigma"
    )
    standard = sigma.rule_standard or default_standard
    view = source.view_for(standard, default_standard=default_standard)
    mapped = view_mappings(
        view or SourceView(standard=standard), standard, source.source, field_maps
    )
    # The sigma view holds the source's own mappings, so they place nothing.
    default = SourceView(standard=standard)
    places = view_mappings(default, standard, "", field_maps) if standard == "sigma" else mapped
    return RuleFields(
        column_types,
        standard=standard,
        steps=field_maps.rule_steps(standard),
        mapped=mapped,
        own=view_mappings(sigma, "sigma", source.source, field_maps, shipped=False),
        log_sources=[*_declared(sigma), *sigma.log_sources],
        places=places,
    )
