#  Project:      dfe-engine
#  File:         sigma/feed_type.py
#  Purpose:      Read Sigma rule files as feed items, and bind one to a source
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The ``sigma`` feed type.

An item is one rule, its text as upstream wrote it. A group matches on the rule's
``product``, ``category``, ``service``, ``level`` and ``status``.
"""

import copy
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from typing import Any, Self

import yaml
from sigma.collection import SigmaCollection, deep_dict_update
from sigma.exceptions import SigmaError
from sigma.rule import SigmaLogSource, SigmaRule

from dfe_engine.feeds.types import (
    Binding,
    Bound,
    Item,
    Rejected,
    SourceView,
    StrictLoader,
    Tuning,
    UnreadableFileError,
    Waiting,
    refuse_deep,
)
from dfe_engine.fieldmap.registry import FieldMapError, FieldMapRegistry
from dfe_engine.sigma.convert import (
    NoReadableFieldError,
    TuningFieldError,
    convert_detection_to_where,
)
from dfe_engine.sigma.log_source import UnboundLogSourceError
from dfe_engine.sigma.naming import UnknownMappingError, lower_logsource
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.sigma.source_mapper import rule_fields, serves
from dfe_engine.sigma.tuning import read_filter
from dfe_engine.source.models import Source

SIGMA = "sigma"

# A rule in one of these states is one upstream has withdrawn.
_RETIRED = frozenset({"deprecated", "unsupported"})
# What a Sigma level is called among a rule's severities.
_SEVERITIES = {
    "informational": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "critical": "critical",
}


# A rule's text as parsed with its log source, or why it doesn't parse.
_Read = tuple[dict[str, Any], SigmaLogSource] | Rejected


class SigmaFeedType:
    """Sigma rules, bound to the sources whose events their log source means."""

    suffixes = (".yml", ".yaml")

    def __init__(
        self,
        *,
        field_maps: Callable[[], FieldMapRegistry | None],
        default_standard: Callable[[], str],
    ) -> None:
        """Keep where the field maps and the deployment's naming standard are read from."""
        self._field_maps = field_maps
        self._default_standard = default_standard
        # Kept by a copy for one pass only: a map or a source may change later.
        self._resolved: dict[tuple[str, str], RuleFields] | None = None
        self._read: dict[str, _Read] | None = None
        self._models: dict[str, Source] | None = None

    def for_pass(self) -> Self:
        """Return a copy that parses each rule and resolves each source once."""
        held = copy.copy(self)
        held._resolved, held._read, held._models = {}, {}, {}
        return held

    def parse(self, path: str, text: str) -> list[Item]:
        """Return each rule of one file. A file of anything else has none.

        Raises:
            UnreadableFileError: The file isn't YAML, nests or expands too far, holds a
                rule that doesn't read or may be cut short, or holds a Sigma filter.
        """
        try:
            return _rules(text)
        except UnreadableFileError:
            raise
        except Exception as exc:  # whatever a malformed file raises, its rules aren't known
            raise UnreadableFileError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc

    def describe(self, body: str) -> Item:
        """Return the title, level, author and tags of one rule."""
        read = None if self._read is None else self._read.get(body)
        return _item(read[0] if isinstance(read, tuple) else self._load(body), body)

    def touches(self, tuning: Tuning, item: Item) -> bool:
        """Return whether the filter's log source and rules take in this rule."""
        held = read_filter(tuning.text)
        for label in ("product", "category", "service"):
            wanted = _lowered(getattr(held.logsource, label))
            if wanted and item.labels.get(label) != wanted:
                return False
        if isinstance(held.filter.rules, str):
            return True
        named = {reference.reference for reference in held.filter.rules}
        if item.id in {_rule_id(name) for name in named}:
            return True
        # Parsing every rule of a feed for its name is slow, and few filters name one.
        if not any(name in item.body for name in named):
            return False
        return self._load(item.body).get("name") in named

    def bind(self, body: str, tunings: Sequence[Tuning], source: SourceView) -> Binding:
        """Bind one rule to *source*, with each filter's condition joined to its own."""
        read = self._read_once(body)
        if isinstance(read, Rejected):
            return read
        rule, logsource = read
        model = self._model(source)
        standard = self._default_standard()
        view = model.view_for("sigma", default_standard=standard)
        if view is None or not serves(
            view,
            product=logsource.product,
            category=logsource.category,
            service=logsource.service,
        ):
            return Waiting("no source with a sigma view takes this rule's log source")
        field_maps = self._field_maps()
        if field_maps is None:
            return Waiting("the field maps aren't loaded")
        try:
            fields = self._fields(model, source, field_maps, standard)
            filters = {tuning.name: read_filter(tuning.text) for tuning in tunings}
            converted = convert_detection_to_where(rule, fields, filters)
        except TuningFieldError as exc:
            return Waiting(f"{source.name}: {exc}")
        except (
            UnboundLogSourceError,
            NoReadableFieldError,
            UnknownMappingError,
            FieldMapError,
        ) as exc:
            return Waiting(f"{source.name}: {_with_requirement(exc, rule)}{_tuned_by(tunings)}")
        except (SigmaError, ValueError) as exc:
            return Rejected(_with_requirement(exc, rule) + _tuned_by(tunings))
        return Bound(
            converted.bound_condition,
            converted.where,
            fields.columns_behind(field["text"] for field in converted.bound_condition["fields"]),
            tuple(converted.missing),
        )

    def _read_once(self, body: str) -> _Read:
        """:meth:`_parsed` of *body*, kept where this copy is for one pass."""
        if self._read is None:
            return self._parsed(body)
        if (found := self._read.get(body)) is None:
            found = self._read[body] = self._parsed(body)
        return found

    def _load(self, body: str) -> Any:
        return yaml.load(body, Loader=StrictLoader)  # noqa: S506, RUF100 - StrictLoader is a SafeLoader

    def _parsed(self, body: str) -> _Read:
        try:
            rule = self._load(body)
            if not isinstance(rule, dict):
                return Rejected("the text isn't a Sigma rule")
            # Its detection alone would match every event the correlation only counts.
            if "correlation" in rule:
                return Rejected("Sigma correlations aren't supported")
            return rule, lower_logsource(SigmaRule.from_dict(rule).logsource)
        except Exception as exc:  # whatever a malformed rule raises, no source runs it
            return Rejected(f"the rule doesn't parse: {exc}")

    def _model(self, source: SourceView) -> Source:
        """*source*'s definition as a model, kept where this copy is for one pass."""
        if self._models is None:
            return Source.model_validate(source.definition)
        if (found := self._models.get(source.name)) is None:
            found = self._models[source.name] = Source.model_validate(source.definition)
        return found

    def _fields(
        self, model: Source, source: SourceView, field_maps: FieldMapRegistry, standard: str
    ) -> RuleFields:
        """:func:`rule_fields` of *source*, kept where this copy is for one pass."""
        kept = {} if self._resolved is None else self._resolved
        if (found := kept.get((source.name, standard))) is None:
            found = kept[source.name, standard] = rule_fields(
                model,
                column_types=source.column_types,
                field_maps=field_maps,
                default_standard=standard,
            )
        return found


def _tuned_by(tunings: Sequence[Tuning]) -> str:
    names = ", ".join(tuning.name for tuning in tunings)
    return f" (with the rule tunings {names})" if names else ""


def _with_requirement(error: Exception, rule: Mapping[str, Any]) -> str:
    """*error* with what the rule says its log source needs, such as an audit setting."""
    logsource = rule.get("logsource")
    needs = logsource.get("definition") if isinstance(logsource, dict) else None
    return (
        f"{error}; the rule says it needs: {' '.join(str(needs).split())}" if needs else str(error)
    )


def _rules(text: str) -> list[Item]:
    docs = list(yaml.load_all(text, Loader=StrictLoader))
    refuse_deep(docs)
    mappings = [doc for doc in docs if isinstance(doc, dict)]
    if any("filter" in doc for doc in mappings):
        raise UnreadableFileError("a Sigma filter goes in rule_tunings, not in a feed")
    collected = any("action" in doc for doc in mappings)
    if collected:
        # A shared document is written out again with every rule it is merged into, so each
        # is counted before the next is made.
        merged: list[Any] = []
        seen = held = 0
        for doc in _merged(mappings):
            seen, held = refuse_deep(doc, seen, held)
            merged.append(doc)
        # pySigma merges into the documents it is given.
        collection = SigmaCollection.from_dicts(
            deepcopy(docs), collect_errors=True, resolve_references=False
        )
        if collection.errors:
            raise UnreadableFileError(str(collection.errors[0])[:200])
        docs = merged
    elif any(_is_cut_short(doc) for doc in mappings):
        raise UnreadableFileError("a rule in it has no detection, so it may be cut short")
    rules = [
        doc
        for doc in docs
        if isinstance(doc, dict) and ("detection" in doc or "correlation" in doc)
    ]
    alone = len(docs) == 1 and not collected
    return [_item(doc, text if alone else _written(doc)) for doc in rules]


def _is_cut_short(doc: Mapping[str, Any]) -> bool:
    """Whether a document says it is a rule and has no detection."""
    # A title alone is also how an issue template or a workflow starts.
    named = "logsource" in doc or {"title", "id"} <= doc.keys()
    return named and not {"detection", "correlation"} & doc.keys()


def _merged(docs: Sequence[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Each rule of a collection with its ``global`` and ``repeat`` documents merged in.

    pySigma's own merged rules change what an author wrote when turned back to text.
    """
    shared: dict[str, Any] = {}
    previous: dict[str, Any] = {}
    for doc in docs:
        action = doc.get("action")
        own = deepcopy({key: value for key, value in doc.items() if key != "action"})
        if action == "global":
            shared = previous = own
        elif action == "reset":
            shared = {}
        elif action == "repeat":
            merged = deep_dict_update(deepcopy(previous), own)
            if previous is shared:
                shared = merged
            previous = merged
            yield merged
        elif "correlation" in own:
            yield own
        else:
            previous = deep_dict_update(own, deepcopy(shared))
            yield previous


def _rule_id(value: Any) -> str:
    """A rule's id in the one spelling of a UUID, so two spellings of it are one rule."""
    text = str(value or "")
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _written(doc: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(doc), sort_keys=False, allow_unicode=True)


def _lowered(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _item(rule: Mapping[str, Any], body: str) -> Item:
    log_source = rule.get("logsource")
    log_source = log_source if isinstance(log_source, dict) else {}
    labels = {
        name: value
        for name in ("product", "category", "service")
        if (value := _lowered(log_source.get(name)))
    }
    level, status = _lowered(rule.get("level")), _lowered(rule.get("status"))
    if level:
        labels["level"] = level
    if status:
        labels["status"] = status
    tags = rule.get("tags")
    return Item(
        id=_rule_id(rule.get("id")),
        body=body,
        title=str(rule.get("title") or ""),
        level=_SEVERITIES.get(level, ""),
        tags=tuple(str(tag) for tag in tags) if isinstance(tags, list) else (),
        author=str(rule.get("author") or ""),
        labels=labels,
        retired=status in _RETIRED,
    )
