"""Field map resolver -- two-tier merge of default + source-specific maps.

Pure function approach: takes FieldMap objects as input, returns merged
mappings dict. No registry dependency.

Resolution priority (highest wins):
    1. Source-specific map overrides
    2. Default map for the standard
    3. Passthrough (field name used as-is if not mapped)

Usage:
    from dfe_engine.fieldmap.resolver import resolve_field_map

    merged = resolve_field_map(default_map=sigma_default, source_map=sigma_win)
    column = merged.get("CommandLine", "CommandLine")
"""

from typing import TYPE_CHECKING

from dfe_engine.fieldmap.models import DEFAULT_MAP_NAME, FieldMap
from dfe_engine.source.models import FieldTarget, SourceView

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry


def resolve_field_map(
    default_map: FieldMap | None = None,
    source_map: FieldMap | None = None,
) -> dict[str, str | FieldTarget]:
    """Resolve a field map by merging default + source-specific maps.

    Priority: source_map > default_map.
    If both are None, returns an empty dict (all fields passthrough).

    Args:
        default_map: The _default map for the standard (base layer).
        source_map: Source-specific map (override layer).

    Returns:
        Merged dict of standard_field -> dfe_column_name.
    """
    merged: dict[str, str | FieldTarget] = {}

    if default_map is not None:
        merged.update(default_map.mappings)

    if source_map is not None:
        merged.update(source_map.mappings)

    return merged


def resolve_registry_mappings(
    registry: FieldMapRegistry,
    standard: str,
    source_name: str | None = None,
    *,
    field_map: str | None = None,
    shipped: bool = True,
) -> dict[str, str | FieldTarget]:
    """Resolve the two-tier registry mappings for a standard + source.

    Convenience over :func:`resolve_field_map`: loads the default and
    source-specific maps from a FieldMapRegistry (missing maps are fine)
    and merges them. Returns an empty dict when the standard has no maps.

    ``field_map`` is a SourceView pin: it names the registry map that forms
    the source-specific layer INSTEAD of the ``source_name`` convention -
    either ``"{standard}/{name}"`` (the leading segment must match
    *standard*) or a bare ``"{name}"``. The standard's ``_default`` map
    stays the base either way, unless ``shipped`` is off and it is the shipped one.

    Raises:
        FieldMapError: *field_map* declares a standard other than *standard*.
    """
    from dfe_engine.fieldmap.registry import FieldMapError, FieldMapNotFoundError

    # A field_map pin replaces the source-name convention for the override
    # layer, so a view can share one named map across many sources.
    override_name = source_name
    if field_map:
        pin = field_map
        if "/" in pin:
            pin_standard, _, pin = pin.partition("/")
            if pin_standard != standard:
                raise FieldMapError(
                    f"field_map {field_map!r} pins standard {pin_standard!r} "
                    f"but the view's standard is {standard!r}"
                )
        override_name = pin

    default_map: FieldMap | None = None
    source_map: FieldMap | None = None

    try:
        # One read of the operator's map, so a delete meanwhile can't swap in the shipped one.
        default_map = registry.get_map(standard) if shipped else registry.operator_map(standard)
    except FieldMapNotFoundError:
        pass

    if override_name and override_name != DEFAULT_MAP_NAME:
        try:
            source_map = registry.get_map(standard, override_name)
        except FieldMapNotFoundError:
            pass

    return resolve_field_map(default_map, source_map)


def view_mappings(
    view: SourceView,
    standard: str,
    source_name: str,
    registry: FieldMapRegistry | None,
    *,
    shipped: bool = True,
) -> dict[str, str | FieldTarget]:
    """The mappings a source's view renders from.

    The registry's two tiers are the base and the view's inline ``custom_mappings``
    win per field. Without a registry only the inline ones apply.

    ``standard`` is the view's own, or the deployment's default when it names none.
    ``shipped`` off leaves out the default map a release ships.

    Raises:
        FieldMapError: The view's ``field_map`` pin names another standard.
    """
    mappings: dict[str, str | FieldTarget] = {}
    if registry is not None:
        mappings = resolve_registry_mappings(
            registry,
            standard,
            source_name,
            field_map=view.field_map,
            shipped=shipped,
        )
    mappings.update(view.custom_mappings)
    return mappings
