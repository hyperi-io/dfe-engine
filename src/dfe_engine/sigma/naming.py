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

Steps apply in order. ``"*"`` serves the products not listed. No steps means the rule's
names are the standard's.
"""

import copy
import functools
from collections.abc import Callable, Container, Iterable, Mapping, Sequence

from sigma.plugins import InstalledSigmaPlugins
from sigma.processing.conditions import LogsourceCondition, RuleProcessingCondition
from sigma.processing.pipeline import ProcessingItem, ProcessingPipeline
from sigma.processing.transformations import AddConditionTransformation, FieldMappingTransformation

from dfe_engine.fieldmap.models import Renames

ANY_PRODUCT = "*"
_OWN = "sigma:"
"""Marks a field the source maps itself, so that no later step renames it."""


class UnknownMappingError(ValueError):
    """A standard has no mapping for a product, or names one that isn't installed."""


type Steps = Sequence[str | Renames]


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
    source: list[RuleProcessingCondition] = []
    if product or step.category or step.service:
        source.append(LogsourceCondition(step.category, product, step.service))
    return ProcessingPipeline(
        items=[ProcessingItem(FieldMappingTransformation(names), rule_conditions=source)]
    )


def unmarked(name: str) -> str | None:
    """Return the Sigma field behind a name the source maps itself, or None for others.

    A package may put a prefix on every name it doesn't know, the marked ones too.
    """
    _, marked, field = name.rpartition(_OWN)
    return field if marked else None


def renaming_for(
    products: Mapping[str, Steps],
    product: str | None,
    *,
    standard: str,
    own: Iterable[str] = (),
) -> ProcessingPipeline:
    """Return the renaming of one product's rules to a standard.

    Args:
        products: The standard's mapping, by Sigma product.
        product: The rule's product, or None when it names none.
        standard: The standard's name, for the error.
        own: The Sigma fields the source maps itself, which are left out of the renaming.

    Returns:
        A new pipeline, because applying one leaves its state behind.

    Raises:
        UnknownMappingError: The standard doesn't cover the product, or names a mapping
            no installed package holds.
    """
    listed = product if product in products else None
    steps = products.get(listed or ANY_PRODUCT)
    if steps is None:
        raise UnknownMappingError(f"{standard} has no mapping for Sigma product {product!r}")
    whole = ProcessingPipeline()
    if marked := {name: f"{_OWN}{name}" for name in own}:
        whole += _renaming(Renames(fields=marked), None)
    for step in steps:
        whole += _renaming(step, listed) if isinstance(step, Renames) else _named(step, standard)
    return whole


def leave_out_unreadable(pipeline: ProcessingPipeline, fields: Container[str]) -> set[str]:
    """Take out the log source tests a pipeline adds on fields a source lacks.

    The rule reached the source through the log source it declares. Kept, such a test
    would be false on every event, so the rule would never match.

    Returns:
        The fields the pipeline no longer tests.
    """
    kept: list[ProcessingItem] = []
    dropped: set[str] = set()
    for item in pipeline.items:
        added = item.transformation
        if isinstance(added, AddConditionTransformation):
            absent = {name for name in added.conditions if name not in fields}
            dropped |= absent
            added.conditions = {k: v for k, v in added.conditions.items() if k not in absent}
            if not added.conditions:
                continue
        kept.append(item)
    pipeline.items = kept
    return dropped
