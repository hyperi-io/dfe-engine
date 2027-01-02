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

from sigma.conditions import ConditionAND, ConditionOR
from sigma.modifiers import SigmaContainsModifier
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
    SigmaCasedString,
    SigmaExists,
    SigmaExpansion,
    SigmaFieldReference,
    SigmaNull,
    SigmaNumber,
    SigmaRegularExpression,
    SigmaString,
    SigmaType,
    SpecialChars,
)

from dfe_engine.fieldmap.models import LogSources, Renames, Values
from dfe_engine.sigma.condition import is_empty_value
from dfe_engine.source.models import LogSource

ANY_PRODUCT = "*"
_OWN = "\x00"
"""Marks a field the source maps itself. No field name can hold it."""
_DOMAINS: Mapping[str, str] = {"User": "AccountDomain"}
"""Each Sigma field Windows writes as ``DOMAIN\\name``, and Sigma's field for a domain alone."""
_BACKSLASH = "\\"
_ANYTHING = [SpecialChars.WILDCARD_MULTI]


class UnknownMappingError(ValueError):
    """A standard has no mapping for a product, or names one that isn't installed."""


class UnknownValueError(ValueError):
    """A rule tests a value the standard's events don't hold."""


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


def _scoped(
    step: Renames | Values, product: str | None, applied: Iterable[PreprocessingTransformation]
) -> ProcessingPipeline:
    """Apply transformations to the rules of one step's log source."""
    source: list[RuleProcessingCondition] = []
    if product or step.category or step.service:
        source.append(LogsourceCondition(step.category, product, step.service))
    return ProcessingPipeline(
        items=[ProcessingItem(each, rule_conditions=source) for each in applied]
    )


def _renaming(step: Renames, product: str | None) -> ProcessingPipeline:
    names: dict[str | None, str | list[str]] = {
        k: v if isinstance(v, str) else list(v) for k, v in step.fields.items()
    }
    prefixes: dict[str | None, str | list[str]] = dict(step.prefixes)
    renames = [FieldMappingTransformation(names), FieldPrefixMappingTransformation(prefixes)]
    return _scoped(step, product, [rename for rename in renames if rename.mapping])


@dataclasses.dataclass
class _StandardValues(DetectionItemTransformation):
    """Write a rule's values as the standard's events hold them, or refuse them."""

    values: Mapping[str, Mapping[str, str]]
    refused: Mapping[str, Sequence[str]]
    standard: str
    as_written: Container[str]
    holds: Container[str]

    def apply_detection_item(self, detection_item: SigmaDetectionItem) -> SigmaDetection | None:
        field = detection_item.field
        if field is None:
            return None
        self._refuse_reference(field, detection_item.value)
        # A field the source holds in a place of its own keeps the values a rule writes.
        if field in self.holds:
            return None
        if lost := self.refused.get(field):
            self._refuse(field, lost, detection_item.value)
        if field not in self.values or field in self.as_written:
            return None
        held = {written.lower(): value for written, value in self.values[field].items()}
        detection_item.value = [self._said(field, held, value) for value in detection_item.value]
        detection_item.disable_conversion_to_plain()
        return None

    def _refuse_reference(self, field: str, values: Iterable[SigmaType]) -> None:
        """Refuse comparing fields whose values the standard's events lose or reword."""

        def rewritten(name: str) -> bool:
            held = name in self.holds or name in self.as_written
            return name in self.values and not held

        for value in values:
            if not isinstance(value, SigmaFieldReference):
                continue
            for name in (field, value.field):
                if name in self.refused and name not in self.holds:
                    other = value.field if name == field else field
                    raise UnknownValueError(
                        f"{self.standard}'s events don't hold every {name} value, so it "
                        f"can't be compared with {unmarked(other) or other}"
                    )
            if rewritten(value.field) and not rewritten(field):
                raise UnknownValueError(
                    f"{self.standard}'s events hold {value.field} in other words than "
                    f"{unmarked(field) or field}, so the two can't be compared"
                )

    def _refuse(self, field: str, lost: Sequence[str], values: Iterable[SigmaType]) -> None:
        for value in values:
            for part in value.values if isinstance(value, SigmaExpansion) else [value]:
                if isinstance(part, SigmaRegularExpression):
                    raise UnknownValueError(
                        f"{self.standard}'s events don't hold every {field} value, "
                        "so no regex can test it"
                    )
                written = _literal(part).casefold()
                if any(text.casefold() in written for text in lost):
                    raise UnknownValueError(
                        f"{self.standard}'s events don't hold {field} {str(part)!r}"
                    )

    def _said(self, field: str, held: Mapping[str, str], value: SigmaType) -> SigmaType:
        match value:
            case _ if _tests_absence(value) or isinstance(value, SigmaExists):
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
        said = SigmaString.from_str(held[written.lower()])
        if isinstance(value, SigmaCasedString):
            return SigmaCasedString.from_sigma_string(said)
        return said


@dataclasses.dataclass
class _SplitAccounts(DetectionItemTransformation):
    r"""Test the domain and the name of each ``DOMAIN\name`` value under their own fields."""

    standard: str
    holds: Container[str]
    domains: Mapping[str, str | None]

    def apply_detection_item(self, detection_item: SigmaDetectionItem) -> SigmaDetection | None:
        item, field = detection_item, detection_item.field
        if field is None or field not in self.domains or field in self.holds:
            return None
        accounts = [value for value in item.value if _holds_backslash(value)]
        if not accounts:
            return None
        domain_field = self.domains[field]

        def test(tested: str | None, values: list[SigmaType]) -> SigmaDetectionItem:
            return dataclasses.replace(item, field=tested, value=values, auto_modifiers=False)

        # Each test carries the item's negation, so a negated item swaps AND and OR.
        swapped = {ConditionAND: ConditionOR, ConditionOR: ConditionAND} if item.negated else {}
        bare = [value for value in item.value if not _holds_backslash(value)]
        tests: list[SigmaDetectionItem | SigmaDetection] = [test(field, bare)] if bare else []
        for domain, name in [self._halves(item, field, value) for value in accounts]:
            halves = [(domain_field, domain), (field, name)]
            said = [
                half for half in halves if any(part != _ANYTHING[0] for part in half[1].s)
            ] or halves[:1]
            if domain_field is None and said[0][0] is None:
                # Left whole, it is refused as a value the standard's events don't hold.
                return None
            both = swapped.get(ConditionAND, ConditionAND)
            tests.append(SigmaDetection([test(at, [half]) for at, half in said], item_linking=both))
        linking = swapped.get(item.value_linking, item.value_linking)
        return SigmaDetection(tests, item_linking=linking)

    def _halves(
        self, item: SigmaDetectionItem, field: str, value: SigmaType
    ) -> tuple[SigmaString, SigmaString]:
        """Return the domain and the name in a value, or refuse one that isn't one of each."""
        if isinstance(value, SigmaString):
            text = [
                each for part in value.s for each in (part if isinstance(part, str) else [part])
            ]
            cut = text.index(_BACKSLASH)
            halves = value[:cut], value[cut + 1 :]
            # A contains with the backslash at its edge says nothing of one half.
            empty = [[], _ANYTHING] if SigmaContainsModifier in item.modifiers else [[]]
            if text.count(_BACKSLASH) == 1 and not any(half.s in empty for half in halves):
                return halves
        written = f" {str(value)!r}" if isinstance(value, SigmaString) else ""
        if (domain := self.domains[field]) is None:
            raise UnknownValueError(f"{self.standard}'s events don't hold {field}{written}")
        raise UnknownValueError(
            f"{self.standard}'s events hold the domain and the name of {field}{written} apart, "
            f"so write them apart, as {unmarked(domain) or domain} and {field}"
        )


def _holds_backslash(value: SigmaType) -> bool:
    match value:
        case SigmaExpansion():
            return any(map(_holds_backslash, value.values))
        case SigmaRegularExpression():
            return _BACKSLASH * 2 in str(value.regexp)
        case SigmaString():
            return _BACKSLASH in _literal(value)
    return False


def _literal(value: SigmaType) -> str:
    """Return the text a value holds as it stands, a wildcard splitting it."""
    if isinstance(value, SigmaString):
        return "\x00".join(part for part in value.s if isinstance(part, str))
    return "null" if isinstance(value, SigmaNull) else str(value)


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
    # Only these steps handle a referenced field apart from the item's own.
    referring = isinstance(item.transformation, FieldMappingTransformationBase | _StandardValues)
    item.match_detection_item = lambda detection_item: (
        (
            not _is_marked(detection_item.field)
            or (
                referring
                and any(
                    isinstance(value, SigmaFieldReference) and not _is_marked(value.field)
                    for value in detection_item.value
                )
            )
        )
        and by_detection(detection_item)
    )
    item.match_field_in_value = lambda value: (
        not (isinstance(value, SigmaFieldReference) and _is_marked(value.field)) and by_value(value)
    )


def _tests_absence(value: SigmaType) -> bool:
    """Return whether a field the event lacks passes a test for *value*."""
    if isinstance(value, SigmaExists):
        return not value.exists
    if isinstance(value, SigmaExpansion):
        return all(map(_tests_absence, value.values))
    return isinstance(value, SigmaNull) or is_empty_value(value)


def _rename_under_names(item: ProcessingItem) -> None:
    """Join a test for absence, or a negated test, with AND where a field has several names.

    pySigma joins the names with OR. A field is absent, or empty, only where every name
    is, and ``|neq`` holds only where no name has the value. ``|neq: ''`` is the
    exception, which holds where any name has a value.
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
            return _Alternatives(done.detection_items, item_linking=linking or done.item_linking)
        return done

    def apply_detection_item(
        detection_item: SigmaDetectionItem,
    ) -> SigmaDetection | SigmaDetectionItem | None:
        negated = detection_item.negated
        absent = [value for value in detection_item.value if _tests_absence(value)]
        if not absent:
            return renamed(detection_item, ConditionAND if negated else None)
        others = [value for value in detection_item.value if not _tests_absence(value)]
        parts = [
            (
                dataclasses.replace(detection_item, value=values, auto_modifiers=False),
                ConditionAND if absence != negated else None,
            )
            for values, absence in ((absent, True), (others, False))
            if values
        ]
        done = [renamed(part, linking) for part, linking in parts]
        if all(each is None for each in done):
            return None
        joined = [each or part for each, (part, _) in zip(done, parts, strict=True)]
        if len(joined) == 1:
            return joined[0]
        linking = ConditionAND if negated else detection_item.value_linking
        return SigmaDetection(joined, item_linking=linking)

    rename.apply_detection_item = apply_detection_item


class _Alternatives(SigmaDetection):
    """The tests a rename made of one, under each of a field's names."""


def _reads(test: SigmaDetection | SigmaDetectionItem, fields: Container[str]) -> bool:
    if isinstance(test, SigmaDetection):
        return any(_reads(each, fields) for each in test.detection_items)
    return test.field is not None and test.field in fields


@dataclasses.dataclass
class _DropUnheld(DetectionItemTransformation):
    """Drop the names the source lacks from a field with several, unless it has none."""

    fields: Container[str]

    def apply_detection(self, detection: SigmaDetection) -> None:
        for each in detection.detection_items:
            if isinstance(each, SigmaDetection):
                self.apply_detection(each)
        if isinstance(detection, _Alternatives):
            held = [each for each in detection.detection_items if _reads(each, self.fields)]
            detection.detection_items = held or detection.detection_items

    def apply_detection_item(self, detection_item: SigmaDetectionItem) -> None:
        return None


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
    holds: Container[str] = (),
    domains: Mapping[str, str | None] | None = None,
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
            aren't rewritten.
        holds: The Sigma fields the source holds in a place of its own, whose values are
            neither refused nor rewritten.
        domains: The Sigma fields whose domain the source's events hold apart, each with
            the field for that domain, or None where the source has none.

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
    values = [step for step in steps if isinstance(step, Values)]
    # Every step's values are for a domain or a name by itself, so accounts are split first.
    for step in values:
        split = {
            field: at
            for field, at in (domains or {}).items()
            if _BACKSLASH in step.refused.get(field, ())
        }
        if split:
            whole += _scoped(step, listed, [_SplitAccounts(standard, holds, split)])
    for step in values:
        said = _StandardValues(step.values, step.refused, standard, as_written, holds)
        whole += _scoped(step, listed, [said])
    for step in steps:
        if isinstance(step, Renames):
            whole += _renaming(step, listed)
        elif isinstance(step, str):
            whole += _named(step, standard)
    # A log source entry says what a mapping's added condition would.
    whole.items = [
        item
        for item in whole.items
        if not isinstance(item.transformation, AddConditionTransformation)
    ]
    for number, item in enumerate(whole.items):
        if not isinstance(item, ProcessingItem):
            continue
        _rename_under_names(item)
        if held and number >= first:
            _spare_own(item)
    # Only once every rename has run does a name say whether the source has it.
    if fields is not None:
        whole.items.append(ProcessingItem(_DropUnheld(fields)))
    return whole


def renamed_to(
    products: Mapping[str, Steps],
    logsource: SigmaLogSource,
    names: Sequence[str],
    *,
    standard: str,
) -> dict[str, list[str]]:
    """Return the name or names the renaming of a log source's rules gives each Sigma field.

    Raises:
        UnknownMappingError: As :func:`renaming_for` raises it.
    """
    renames = {
        product: [step for step in steps if not isinstance(step, Values)]
        for product, steps in products.items()
    }
    # A rule testing every name, for the renaming to rewrite.
    probe = SigmaRule.from_dict(
        {
            "title": "n",
            "logsource": {"category": "n"},
            "detection": {"n": {"n": 1}, "condition": "n"},
        }
    )
    probe.logsource = logsource
    probe.detection.detections = {
        name: SigmaDetection([SigmaDetectionItem(name, [], [SigmaString("n")])]) for name in names
    }
    renaming_for(renames, logsource.product, standard=standard).apply(probe)

    def tested(test: SigmaDetection | SigmaDetectionItem) -> list[str]:
        if isinstance(test, SigmaDetection):
            return [name for each in test.detection_items for name in tested(each)]
        return [test.field] if test.field is not None else []

    return {name: tested(probe.detection.detections[name]) for name in names}


def values_fields(products: Mapping[str, Steps], product: str | None) -> set[str]:
    """Return the Sigma fields a standard writes other values for, for one product's rules."""
    steps = _steps_for(products, product)[1] or ()
    return {field for step in steps if isinstance(step, Values) for field in step.values}


def domain_fields(products: Mapping[str, Steps], product: str | None) -> dict[str, str]:
    """Return the Sigma fields a standard never holds a backslash in, each with its domain's."""
    steps = _steps_for(products, product)[1] or ()
    refused = [step.refused for step in steps if isinstance(step, Values)]
    return {
        field: domain
        for field, domain in _DOMAINS.items()
        if any(_BACKSLASH in lost.get(field, ()) for lost in refused)
    }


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
