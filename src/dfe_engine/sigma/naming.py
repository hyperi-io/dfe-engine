#  Project:      dfe-engine
#  File:         sigma/naming.py
#  Purpose:      How a Sigma rule's fields are renamed to a naming standard's
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rename a Sigma rule's fields to a naming standard's.

The mapping is data in the standard's field map, by Sigma product. Each step is either
the name of a mapping an installed pySigma package holds, or the renames themselves::

    windows: [ecs_windows]
    linux:
      - fields: {User: user.name}
      - category: process_creation
        fields: {Image: process.executable}
      - prefixes: {Processes.: ""}
      - values: {Initiated: {"true": egress, "false": ingress}}
      - log_sources:
          - category: process_creation
            where: [{event.category: process, event.type: start}]

Renaming steps apply in order. ``"*"`` serves the products not listed. None of them means
the rule's names are the standard's. A ``values`` step applies before any renaming, and a
``log_sources`` step renames nothing.
"""

import copy
import dataclasses
import functools
from collections.abc import Callable, Container, Iterable, Mapping, Sequence

from sigma.conditions import ConditionAND
from sigma.correlations import SigmaCorrelationRule
from sigma.plugins import InstalledSigmaPlugins
from sigma.processing.conditions import LogsourceCondition, RuleProcessingCondition
from sigma.processing.pipeline import ProcessingItem, ProcessingPipeline
from sigma.processing.transformations import (
    AddConditionTransformation,
    FieldMappingTransformation,
    FieldPrefixMappingTransformation,
)
from sigma.processing.transformations.base import (
    DetectionItemTransformation,
    FieldMappingTransformationBase,
    PreprocessingTransformation,
)
from sigma.rule import SigmaDetection, SigmaDetectionItem, SigmaLogSource, SigmaRule
from sigma.types import (
    SigmaBool,
    SigmaExists,
    SigmaFieldReference,
    SigmaNull,
    SigmaNumber,
    SigmaString,
    SigmaType,
)

from dfe_engine.fieldmap.models import LogSources, Renames, Values
from dfe_engine.source.models import LogSource

ANY_PRODUCT = "*"
_OWN = "\x00"
"""Marks a field the source maps itself. No field name can hold it."""


class UnknownMappingError(ValueError):
    """A standard has no mapping for a product, or names one that isn't installed."""


class UnknownValueError(ValueError):
    """A rule tests a value the standard has no word of its own for."""


type Steps = Sequence[str | Renames | Values | LogSources]


@functools.cache
def _installed() -> Mapping[str, ProcessingPipeline | Callable[[], ProcessingPipeline]]:
    return InstalledSigmaPlugins.autodiscover().pipelines


def _named(name: str, standard: str) -> ProcessingPipeline:
    # pySigma's own resolver opens an unknown name as a file.
    found = _installed().get(name)
    if found is None:
        raise UnknownMappingError(
            f"{standard} names the mapping {name!r}, which no installed package holds"
        )
    return copy.deepcopy(found) if isinstance(found, ProcessingPipeline) else found()


def _renaming(step: Renames, product: str | None) -> ProcessingPipeline:
    names: dict[str | None, str | list[str]] = {
        k: v if isinstance(v, str) else list(v) for k, v in step.fields.items()
    }
    prefixes: dict[str | None, str | list[str]] = dict(step.prefixes)
    source: list[RuleProcessingCondition] = []
    if product or step.category or step.service:
        source.append(LogsourceCondition(step.category, product, step.service))
    renames = [FieldMappingTransformation(names), FieldPrefixMappingTransformation(prefixes)]
    return ProcessingPipeline(
        items=[
            ProcessingItem(rename, rule_conditions=source) for rename in renames if rename.mapping
        ]
    )


@dataclasses.dataclass
class _StandardValues(DetectionItemTransformation):
    """Write a rule's values as the standard's events hold them."""

    values: Mapping[str, Mapping[str, str]]
    standard: str
    as_written: Container[str]

    def apply_detection_item(self, detection_item: SigmaDetectionItem) -> None:
        field = detection_item.field
        if field is None or field not in self.values or field in self.as_written:
            return
        held = {written.lower(): value for written, value in self.values[field].items()}
        detection_item.value = [self._said(field, held, value) for value in detection_item.value]
        detection_item.disable_conversion_to_plain()

    def _said(self, field: str, held: Mapping[str, str], value: SigmaType) -> SigmaType:
        match value:
            case SigmaNull() | SigmaExists():
                return value
            case SigmaBool():
                written = str(value.boolean)
            case SigmaNumber():
                written = str(value.number)
            case SigmaString() if not value.contains_special():
                written = str(value)
            case _:
                written = None
        if written is None or written.lower() not in held:
            raise UnknownValueError(
                f"{self.standard} has no value for {field} {str(value)!r}, "
                f"only for {', '.join(sorted(held))}"
            )
        return SigmaString.from_str(held[written.lower()])


def _values(
    step: Values, product: str | None, standard: str, as_written: Container[str]
) -> ProcessingPipeline:
    source: list[RuleProcessingCondition] = []
    if product or step.category or step.service:
        source.append(LogsourceCondition(step.category, product, step.service))
    said = _StandardValues(step.values, standard, as_written)
    return ProcessingPipeline(items=[ProcessingItem(said, rule_conditions=source)])


def marked(name: str) -> str:
    """Mark a Sigma field the source maps itself."""
    return f"{_OWN}{name}"


def unmarked(name: str) -> str | None:
    """Return the Sigma field behind a name the source maps itself, or None for others.

    A package may put a prefix on every name it doesn't know, the marked ones too.
    """
    _, mark, field = name.rpartition(_OWN)
    return field if mark else None


def _is_marked(name: str | None) -> bool:
    return name is not None and _OWN in name


def _spare_own(item: ProcessingItem) -> None:
    """Keep a step off the fields the source maps itself, its field checks too."""
    by_name = item.match_field_name
    by_detection = item.match_detection_item
    by_value = item.match_field_in_value
    item.match_field_name = lambda field: not _is_marked(field) and by_name(field)
    item.match_detection_item = lambda detection_item: (
        not _is_marked(detection_item.field) and by_detection(detection_item)
    )
    item.match_field_in_value = lambda value: (
        not (isinstance(value, SigmaFieldReference) and _is_marked(value.field)) and by_value(value)
    )


def _tests_absence(value: SigmaType) -> bool:
    return isinstance(value, SigmaNull) or (isinstance(value, SigmaExists) and not value.exists)


def _rename_under_names(item: ProcessingItem, spread: list[SigmaDetection]) -> None:
    """Keep what a rename to several names says, which is one field under each of them.

    A test for absence passes only where every name lacks the field, so those are joined
    with AND and not with OR. Every set of names is added to *spread*.
    """
    rename = item.transformation
    if not isinstance(rename, FieldMappingTransformationBase):
        return
    rename_item = rename.apply_detection_item

    def renamed(
        detection_item: SigmaDetectionItem, linking: type[ConditionAND] | None = None
    ) -> SigmaDetection | SigmaDetectionItem | None:
        done = rename_item(detection_item)
        if isinstance(done, SigmaDetection):
            if linking:
                done = SigmaDetection(done.detection_items, item_linking=linking)
            spread.append(done)
        return done

    def apply_detection_item(
        detection_item: SigmaDetectionItem,
    ) -> SigmaDetection | SigmaDetectionItem | None:
        absent = [value for value in detection_item.value if _tests_absence(value)]
        if not absent:
            return renamed(detection_item)
        others = [value for value in detection_item.value if not _tests_absence(value)]
        parts = [
            (dataclasses.replace(detection_item, value=values, auto_modifiers=False), linking)
            for values, linking in ((absent, ConditionAND), (others, None))
            if values
        ]
        done = [renamed(part, linking) for part, linking in parts]
        if all(each is None for each in done):
            return None
        joined = [each or part for each, (part, _) in zip(done, parts, strict=True)]
        if len(joined) == 1:
            return joined[0]
        return SigmaDetection(joined, item_linking=detection_item.value_linking)

    rename.apply_detection_item = apply_detection_item


@dataclasses.dataclass
class _HeldNames(PreprocessingTransformation):
    """Test a field with several names under those the source has, where it has any."""

    spread: list[SigmaDetection]
    fields: Container[str]

    def apply(self, rule: SigmaRule | SigmaCorrelationRule) -> None:
        for detection in self.spread:
            if held := [part for part in detection.detection_items if self._holds(part)]:
                detection.detection_items = held

    def _holds(self, part: SigmaDetection | SigmaDetectionItem) -> bool:
        if isinstance(part, SigmaDetection):
            return any(map(self._holds, part.detection_items))
        return part.field is not None and part.field in self.fields


def lower_logsource(logsource: SigmaLogSource) -> SigmaLogSource:
    """Return the log source in lower case.

    Sources are matched to a rule whatever its case, and a mapping's conditions are not.
    """
    facets = {
        name: value.lower()
        for name in ("category", "product", "service")
        if (value := getattr(logsource, name))
    }
    return dataclasses.replace(logsource, **facets)


def renaming_for(
    products: Mapping[str, Steps],
    product: str | None,
    *,
    standard: str,
    own: Iterable[str] = (),
    fields: Container[str] | None = None,
    as_written: Container[str] = (),
) -> ProcessingPipeline:
    """Return the renaming of one product's rules to a standard.

    Args:
        products: The standard's mapping, by Sigma product.
        product: The rule's product, or None when it names none.
        standard: The standard's name, for the error.
        own: The Sigma fields the source maps itself, which are left out of the renaming.
        fields: The fields the source has. A field with several names is tested under
            those of them it has, or under them all where it has none. None tests them all.
        as_written: The Sigma fields the source holds as a rule writes them, whose values
            are left alone.

    Returns:
        A new pipeline, because applying one leaves its state behind.

    Raises:
        UnknownMappingError: The standard doesn't cover the product, or names a mapping
            no installed package holds.
    """
    listed, steps = _steps_for(products, product)
    if steps is None:
        raise UnknownMappingError(f"{standard} has no mapping for Sigma product {product!r}")
    whole = ProcessingPipeline()
    held = {name: marked(name) for name in own}
    if held:
        whole += _renaming(Renames(fields=held), None)
    first = len(whole.items)
    for step in steps:
        if isinstance(step, Values):
            whole += _values(step, listed, standard, as_written)
    for step in steps:
        if isinstance(step, Renames):
            whole += _renaming(step, listed)
        elif isinstance(step, str):
            whole += _named(step, standard)
    spread: list[SigmaDetection] = []
    for number, item in enumerate(whole.items):
        if not isinstance(item, ProcessingItem):
            continue
        _rename_under_names(item, spread)
        if not held or number < first:
            continue
        _spare_own(item)
        if isinstance(added := item.transformation, AddConditionTransformation):
            added.conditions = {held.get(k, k): v for k, v in added.conditions.items()}
    if fields is not None:
        whole += ProcessingPipeline(items=[ProcessingItem(_HeldNames(spread, fields))])
    return whole


def _steps_for(
    products: Mapping[str, Steps], product: str | None
) -> tuple[str | None, Steps | None]:
    """Return the product the standard lists for a rule's, if any, and the steps it takes."""
    listed = product.lower() if product and product.lower() in products else None
    return listed, products.get(listed or ANY_PRODUCT)


def log_sources_for(products: Mapping[str, Steps], product: str | None) -> list[LogSource]:
    """Return the log source entries a standard holds for one product's rules."""
    steps = _steps_for(products, product)[1] or ()
    return [entry for step in steps if isinstance(step, LogSources) for entry in step.log_sources]


def drop_added_tests(pipeline: ProcessingPipeline) -> None:
    """Take out the log source tests a pipeline adds, which a log source entry replaces."""
    pipeline.items = [
        item
        for item in pipeline.items
        if not isinstance(item.transformation, AddConditionTransformation)
    ]
