#  Project:      dfe-engine
#  File:         tests/support/feed_types.py
#  Purpose:      A feed type made up for the tests
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A feed type that nothing ships, so the feed code is tested with no Sigma in it.

A file is a YAML mapping of ``items``. An item names the columns it ``reads`` and the value
it ``wants``, and binds to any source holding those columns. Its ``sql`` is another wording
of the same test.
"""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import date
from typing import Any, override

from dfe_engine.feeds.trial import Condition, DayCounts, TrialUnavailableError
from dfe_engine.feeds.types import (
    Binding,
    Bound,
    FeedType,
    Item,
    Rejected,
    SourceView,
    Tuning,
    UnreadableFileError,
    Waiting,
    refuse_deep,
)
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_dump_string, yaml_load_string

NAME = "made-up"


class MadeUpType(FeedType):
    """The made-up type."""

    suffixes = (".yaml",)

    @override
    def parse(self, path: str, text: str) -> Sequence[Item]:
        try:
            doc = yaml_load_string(text)
            entries = doc["items"]
            refuse_deep(doc)
            return [self.describe(yaml_dump_string(dict(entry))) for entry in entries]
        except (*STORED_YAML_ERRORS, KeyError, TypeError, ValueError) as exc:
            raise UnreadableFileError(f"not a made-up file: {exc}") from exc

    @override
    def describe(self, body: str) -> Item:
        entry: dict[str, Any] = yaml_load_string(body)
        return Item(
            id=str(entry.get("id", "")),
            body=body,
            title=str(entry.get("title", "")),
            level=str(entry.get("level", "")),
            tags=tuple(entry.get("tags", ())),
            author=str(entry.get("author", "")),
            labels={k: str(v) for k, v in dict(entry.get("labels", {})).items()},
            retired=bool(entry.get("retired", False)),
        )

    @override
    def touches(self, tuning: Tuning, item: Item) -> bool:
        return tuning.held.touches(replace(item, labels={"product": "windows"} | dict(item.labels)))

    @override
    def is_edited(self, block: Mapping[str, Any], where_clause: str) -> bool:
        return block.get("digest", where_clause) != where_clause

    @override
    def bind(self, body: str, tunings: Sequence[Tuning], source: SourceView) -> Binding:
        """Bind *body*, which wants what it says and nothing a tuning's selection holds."""
        entry: dict[str, Any] = yaml_load_string(body)
        if reason := entry.get("reject"):
            return Rejected(str(reason))
        reads = [str(column) for column in entry.get("reads", ())]
        if missing := sorted(set(reads) - source.columns):
            return Waiting(f"{source.name} has no column {', '.join(missing)}")
        wants, tested = str(entry.get("wants", "")), set()
        for tuning in tunings:
            [(column, value)] = json.loads(tuning.text)["filter"]["selection"].items()
            if column not in source.columns:
                return Waiting(f"the rule tuning {tuning.name!r} tests {column}")
            tested.add(str(column))
            wants += f" not {value}" if column in reads else f" not {column} {value}"
        where = str(entry.get("sql") or " AND ".join(f"{column} = '{wants}'" for column in reads))
        return Bound(
            block={"form": NAME, "reads": reads, "wants": wants, "digest": where},
            where_clause=where,
            columns=frozenset(reads) | tested,
            missing=tuple(entry.get("missing", ())),
        )


class TallyingType(MadeUpType):
    """The made-up type, counting its binds and saying everything one could depend on.

    An item that wants ``bound`` binds as the made-up type does. Any other waits, and
    its reason is what was read.
    """

    def __init__(self) -> None:
        self.binds = 0
        # Stands for what a type reads besides the source, such as a map or a setting.
        self.field_map: dict[str, str] = {}
        self.default_standard = "sigma"
        self.setting = 1

    @override
    def bind(self, body: str, tunings: Sequence[Tuning], source: SourceView) -> Binding:
        self.binds += 1
        if yaml_load_string(body).get("wants") == "bound":
            return super().bind(body, tunings, source)
        read: list[object] = [source.name, body, source.database, source.table]
        read.append(sorted(source.columns))
        read.append(dict(source.column_types))
        read += [source.definition, self.field_map, self.default_standard, self.setting]
        read.append([tuning.text for tuning in tunings])
        return Waiting(repr(read))


def runs_as(condition: Condition) -> str:
    """What a rule wants, or its ``where_clause`` where someone edited that."""
    edited = MadeUpType().is_edited(condition.block, condition.where_clause)
    return condition.where_clause if edited else condition.block["wants"]


def item_file(*items: dict[str, Any]) -> str:
    """The text of one made-up file holding *items*."""
    return yaml_dump_string({"items": [dict(item) for item in items]})


class NoTrials:
    """Stands where nothing can count, so only what needs no count is done."""

    def ready(self, source: SourceView, tenants: Collection[str]) -> frozenset[str]:
        """No tenant, so every org waits."""
        return frozenset()

    def count(
        self,
        rules: Mapping[str, Condition],
        source: SourceView,
        tenants: Sequence[str],
        day: date,
        *,
        check: Callable[[], None],
    ) -> DayCounts:
        """Refuse.

        Raises:
            TrialUnavailableError: Always.
        """
        raise TrialUnavailableError("this engine has nothing to count matches with")
