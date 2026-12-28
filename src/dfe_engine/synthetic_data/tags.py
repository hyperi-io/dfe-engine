#  Project:      dfe-engine
#  File:         synthetic_data/tags.py
#  Purpose:      Place the synthetic marker in an event's tags without changing their shape
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where the synthetic marker lands in an event.

An event is marked in ``_tags`` and in ``tags``, whichever of them it has,
because common header versions differ on which one they read first. An event
with neither gets ``tags.synthetic``.

An object takes the key ``synthetic``. An ECS keyword array (``Array(String)``)
takes the marker as a keyword, because the loader refuses an object for that
column.
"""

from collections.abc import Mapping
from typing import Any

from dfe_engine.synthetic_data.models import SyntheticDataError

SYNTHETIC_TAG = "synthetic"

TAG_FIELDS = ("_tags", "tags")
"""The fields the common header reads its ``_tags`` column from, the current header's first choice first."""


def merge_tags(event: dict[str, Any], tags: Mapping[str, Any]) -> None:
    """Merge ``tags`` into the event's tag fields, keeping the shape each one has.

    The first of :data:`TAG_FIELDS` the event has takes every tag, and the other
    takes the marker alone, where it can hold one. An object keeps a key it
    already holds, except the marker. A string or list becomes a list with
    ``synthetic`` appended once.

    Args:
        event: The generated event, edited in place.
        tags: The marker plus any extra tags the caller asked for.

    Raises:
        SyntheticDataError: If the first tag field is neither an object, a
            string nor a list, or if extra tags (anything but the marker) are
            asked of a string or list, which can only hold keywords.
    """
    if not tags:
        return
    first, *others = [field for field in TAG_FIELDS if event.get(field) is not None] or ["tags"]
    event[first] = _merged(field=first, node=event.get(first), tags=tags)
    if SYNTHETIC_TAG not in tags:
        return
    marker = {SYNTHETIC_TAG: tags[SYNTHETIC_TAG]}
    for field in others:
        if isinstance(event[field], dict | str | list):
            event[field] = _merged(field=field, node=event[field], tags=marker)


def _merged(*, field: str, node: Any, tags: Mapping[str, Any]) -> dict[str, Any] | list[Any]:
    """The value of a tag field with ``tags`` merged into it."""
    if node is None:
        return dict(tags)
    if isinstance(node, dict):
        added = {k: v for k, v in tags.items() if k == SYNTHETIC_TAG or k not in node}
        return {**node, **added}
    if isinstance(node, str):
        keywords = [node]
    elif isinstance(node, list):
        keywords = list(node)
    else:
        raise SyntheticDataError(
            f"cannot place the {SYNTHETIC_TAG!r} marker: the event's {field} is "
            f"{type(node).__name__}, not an object, a string or a list"
        )
    extras = sorted(key for key in tags if key != SYNTHETIC_TAG)
    if extras:
        raise SyntheticDataError(
            f"extra tags {extras} need an object-shaped {field} field, but this "
            f"event's {field} is a keyword list"
        )
    if tags.get(SYNTHETIC_TAG) and SYNTHETIC_TAG not in keywords:
        keywords.append(SYNTHETIC_TAG)
    return keywords
