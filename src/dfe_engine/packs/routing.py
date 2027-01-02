#  Project:      dfe-engine
#  File:         packs/routing.py
#  Purpose:      Place a pack's sources in the receiver's rule order, and find what they overlap
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where a pack's sources run among the receiver's rules.

The first rule that matches takes a record, so a pack's source goes ahead of a generic one
for the same log.
"""

from collections.abc import Collection, Mapping, Sequence
from fnmatch import fnmatchcase

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.ingest.models import RuleOrder
from dfe_engine.services.source_routing import SOURCE_FIELD, SOURCE_RULE_PREFIX
from dfe_engine.source.catalogue import BEATS_DATASET_FIELDS
from dfe_engine.source.models import Source, SourceMatch
from dfe_engine.yaml_utils import STORED_YAML_ERRORS


def reordered(order: RuleOrder, made: Sequence[str], deleted: Collection[str]) -> RuleOrder:
    """Return *order* with the sources *made* first and those *deleted* left out."""
    first = [f"{SOURCE_RULE_PREFIX}{name}" for name in made]
    moved = {*first, *(f"{SOURCE_RULE_PREFIX}{name}" for name in deleted)}
    rest = [block for block in order.ids(SOURCE_FIELD) if block not in moved]
    return order.with_ids(SOURCE_FIELD, [*first, *rest])


def takes(match: SourceMatch, dataset: str) -> bool:
    """Whether a test in *match* accepts *dataset*, where a ``*`` at the end is any ending.

    A negated test or group is left out, so it never counts as taking one.
    """
    if match.negate:
        return False
    if not match.is_test:
        return any(takes(part, dataset) for part in match.parts)
    stem, value = dataset.removesuffix("*"), match.value
    if match.operator == "equals":
        return fnmatchcase(value, dataset)
    if match.operator == "starts_with":
        return stem.startswith(value) or (stem != dataset and value.startswith(stem))
    if match.operator == "ends_with":
        return dataset.endswith(value)
    if match.operator == "includes":
        return value in stem
    return match.operator == "exists" and match.field in BEATS_DATASET_FIELDS


def overlaps(crud: GitCrud, covers: Mapping[str, Sequence[str]], own: Collection[str]) -> list[str]:
    """Return one line for each deployed source that matches a dataset one in *covers* takes.

    The pack orders its *own* sources, so two of those are no overlap.
    """
    found: list[str] = []
    for name in crud.list("sources") if covers else ():
        if name in own:
            continue
        try:
            source = Source.model_validate(crud.get("sources", name))
            match = source.match
        except STORED_YAML_ERRORS:
            continue
        if source.deployed_version is None or source.state != "active" or match is None:
            continue
        for mine, datasets in covers.items():
            shared = [dataset for dataset in datasets if takes(match, dataset)]
            if shared:
                found.append(
                    f"sources/{mine} and sources/{name} both match {', '.join(shared)}: the one "
                    "first in the rule order takes the records"
                )
    return found
