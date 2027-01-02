#  Project:      dfe-engine
#  File:         yaml_utils.py
#  Purpose:      Consolidated YAML operations using ruamel.yaml
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2025 HYPERI PTY LIMITED

"""YAML and data utilities for dfe-engine.

Provides YAML operations via ruamel.yaml (YAML 1.2, preserves comments)
and a recursive deep-merge for dict/list/set composition.

Usage:
    from dfe_engine.yaml_utils import yaml_load, yaml_dump, deep_merge

    data = yaml_load(file_path)
    deep_merge(base, overrides)  # mutates base in-place
"""

import copy
import math
import os
import re
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import _CacheInfo
from io import StringIO
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import (
    YAML,
    MappingNode,
    RoundTripRepresenter,
    SafeConstructor,
    ScalarNode,
    SequenceNode,
    YAMLError,
)
from ruamel.yaml.error import MarkedYAMLError
from ruamel.yaml.events import CollectionEndEvent, CollectionStartEvent
from ruamel.yaml.resolver import implicit_resolvers
from ruamel.yaml.scalarstring import LiteralScalarString
from scalo.logger import logger

from dfe_engine.schema_cache import reseed_clears
from dfe_engine.yaml_health import FailureReason, write_health

# ruamel YAML instances carry mutable parser/emitter state and are NOT
# thread-safe: a single shared instance dumped/loaded from two threads at once
# corrupts that state and can emit a file with two documents (a ComposerError on
# the next read). FastAPI runs sync handlers in a worker-thread pool and
# background tasks run in their own threads, so
# concurrent YAML ops across threads are real. Give each thread its own
# instances via thread-local storage - no shared mutable state, no lock.
_local = threading.local()


# Never wrap a scalar. ruamel folds a scalar past 80 columns, and re-reading
# turns each fold back into a space, so the content changes. Block scalars avoid
# folding, but the safe loader discards scalar style: content written as a block
# returns plain, and the next write of that document emits it folded.
_NO_WRAP = 1 << 30


_MOST_NESTED = 100
"""The deepest a document's lists and mappings may nest."""

_MAX_ALIAS_NODES = 100_000
"""Nodes aliases may add to a document beyond the ones it spells out."""


class _BoundedConstructor(SafeConstructor):
    """The safe constructor, refusing merge keys that chain or take in too much."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._count_afresh()

    def _count_afresh(self) -> None:
        self._counted: set[Any] = set()
        self._merged = self._chained = 0

    def get_single_data(self) -> Any:
        """Build the next document."""
        # A kept loader keeps its constructor.
        self._count_afresh()
        return super().get_single_data()

    def flatten_mapping(self, node: Any) -> Any:
        """Merge in the node's merge keys, once what they take in is counted."""
        if node not in self._counted:
            self._counted.add(node)
            self._chained += 1
            if self._chained > _MOST_NESTED:
                raise YamlLimitError(f"merge keys chain over {_MOST_NESTED} mappings")
            self._count_merged(node)
            self._chained -= 1
        return super().flatten_mapping(node)

    def _count_merged(self, node: Any) -> None:
        # Counted ahead of the merge, as a few merges of merges outgrow the memory.
        merges = [value for key, value in node.value if key.tag == "tag:yaml.org,2002:merge"]
        for value in merges:
            for merged in value.value if isinstance(value, SequenceNode) else [value]:
                if not isinstance(merged, MappingNode):
                    continue
                self.flatten_mapping(merged)
                self._merged += len(merged.value)
                if self._merged > _MAX_ALIAS_NODES:
                    raise YamlLimitError(f"merge keys take in over {_MAX_ALIAS_NODES} values")


def _safe() -> YAML:
    inst = getattr(_local, "safe", None)
    if inst is None:
        inst = YAML(typ="safe")
        inst.Constructor = _BoundedConstructor  # noqa: V101
        inst.default_flow_style = False
        inst.width = _NO_WRAP
        _local.safe = inst
    return inst


_YAML_1_1 = yaml.resolver.Resolver()


class _Representer(RoundTripRepresenter):
    """Quotes each string YAML 1.1 takes for another type, as the directory stores and Helm read it."""


def _string(representer: Any, text: str) -> ScalarNode:
    tag = _YAML_1_1.resolve(yaml.ScalarNode, text, (True, False))
    style = None if tag == _YAML_1_1.DEFAULT_SCALAR_TAG else "'"
    return representer.represent_scalar("tag:yaml.org,2002:str", text, style=style)


_Representer.add_representer(str, _string)


def _rt() -> YAML:
    inst = getattr(_local, "rt", None)
    if inst is None:
        inst = YAML()
        inst.Representer = _Representer
        inst.default_flow_style = False
        inst.preserve_quotes = True
        inst.width = _NO_WRAP
        inst.indent(mapping=2, sequence=4, offset=2)
        _local.rt = inst
    return inst


STORED_YAML_ERRORS = (YAMLError, ValueError, TypeError)
"""What loading a hand-edited file raises: a value ruamel can't build raises its own error."""


class YamlLimitError(YAMLError):
    """A document nested past :data:`_MOST_NESTED`, or whose aliases loop or expand past :data:`_MAX_ALIAS_NODES`."""


# The start of each line that can open block collections.
_BLOCK_OPENERS = re.compile("(?:^|[\n\r])([-?: \t\ufeff]*)")
# After one of these, ruamel opens a block collection in the middle of a line.
_ODD_BREAKS = re.compile("[\x85\u2028\u2029]")


def refuse_nested(text: str, name: str) -> None:
    """Refuse a document nested past :data:`_MOST_NESTED`, before a loader recurses into it.

    Raises:
        YamlLimitError: *text* nests too deep.
    """
    # A column opens at most a mapping and a list at its indent, and a bracket one collection.
    columns = 1 + max(map(len, _BLOCK_OPENERS.findall(text)))
    most = 2 * columns + text.count("[") + text.count("{")
    if most <= _MOST_NESTED and not _ODD_BREAKS.search(text):
        return
    if yaml.__with_libyaml__ and not _PARSERS_DIFFER.search(text):
        try:
            _count_nesting(yaml.parse(text, Loader=yaml.CSafeLoader), name)
            return
        except yaml.YAMLError:
            pass  # ruamel may read on where libyaml stops
    try:
        _count_nesting(YAML(typ="safe").parse(StringIO(text)), name)
    except YamlLimitError:
        raise
    except YAMLError, ValueError:
        return  # the load says what is wrong with it


def _count_nesting(events: Iterable[Any], name: str) -> None:
    depth = 0
    for event in events:
        if isinstance(event, yaml.CollectionStartEvent | CollectionStartEvent):
            depth += 1
            if depth > _MOST_NESTED:
                raise YamlLimitError(f"{name}: nested deeper than {_MOST_NESTED} levels")
        elif isinstance(event, yaml.CollectionEndEvent | CollectionEndEvent):
            depth -= 1


class YamlValueError(ValueError):
    """A document holds a value that can't be built."""


def _alias_bounded(data: Any, text: str, name: str) -> Any:
    """Return *data*, refusing alias loops, and aliases that nest or expand it past the limits.

    The safe loader shares one object per anchor, so a few KiB of aliases can stand for
    billions of nodes in any later walk. Sizes are memoised by object, so this walk is
    linear in the nodes the document spells out.
    """
    if "&" not in text:
        return data
    sizes: dict[int, int] = {}
    depths: dict[int, int] = {}
    open_nodes: set[int] = set()
    spelled = 0
    stack: list[tuple[Any, bool]] = [(data, False)]
    while stack:
        node, children_done = stack.pop()
        if not isinstance(node, dict | list):
            continue
        key = id(node)
        children = list(node.values()) if isinstance(node, dict) else node
        if children_done:
            sizes[key] = 1 + sum(sizes.get(id(child), 1) for child in children)
            depths[key] = 1 + max((depths.get(id(child), 0) for child in children), default=0)
            if depths[key] > _MOST_NESTED:
                raise YamlLimitError(f"{name}: nested deeper than {_MOST_NESTED} levels")
            spelled += 1 + sum(not isinstance(child, dict | list) for child in children)
            continue
        if key in sizes:
            continue
        if key in open_nodes:
            raise YamlLimitError(f"{name}: an alias refers to a node that contains it")
        open_nodes.add(key)
        stack.append((node, True))
        stack.extend((child, False) for child in children)
    added = sizes.get(id(data), 1) - max(spelled, 1)
    if added > _MAX_ALIAS_NODES:
        raise YamlLimitError(
            f"{name}: aliases expand it by {added} nodes, past the {_MAX_ALIAS_NODES} allowed"
        )
    return data


def _safe_load(text: str, name: str) -> Any:
    """Load *text*, whose errors give their kind, *name* and any line, and none of its content."""
    refuse_nested(text, name)
    stream = StringIO(text)
    stream.name = name  # ruamel names the file in its errors from this.
    loader = _safe()
    _local.safe = None  # ruamel can carry state out of a document it refuses into the next load.
    try:
        data = loader.load(stream)
    except YamlLimitError as exc:
        raise YamlLimitError(f"{name}: {exc}") from None
    except MarkedYAMLError as exc:
        exc.context = exc.note = None
        exc.problem = type(exc).__name__
        exc.args = ()
        raise exc from None
    except ValueError as exc:
        kind = type(exc).__name__
        raise YamlValueError(f"{name}: {kind}, a value in it can't be built") from None
    except YAMLError, TypeError:
        raise
    except Exception:  # ruamel lets through whatever building a value raises
        raise YamlValueError(f"{name}: a value in it can't be built") from None
    # ruamel keeps a %YAML directive's version for every later load of the same loader.
    if "%YAML" not in text:
        _local.safe = loader
    return _alias_bounded(data, text, name)


def yaml_load(source: str | Path) -> Any:
    """Load YAML from a file path.

    Args:
        source: Path to the YAML file

    Returns:
        Parsed YAML content

    Raises:
        YAMLError: If the YAML is invalid, or its aliases loop or expand past the budget
        YamlValueError: If the file isn't UTF-8, or holds a value that can't be built
        FileNotFoundError: If the file doesn't exist
    """
    path = Path(source)
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise YamlValueError(f"{path}: not UTF-8") from None
    return _safe_load(text, str(path))


_PARSED_MIN_CHARGE = 512
"""What each kept file counts against its limit at least, so empty files still evict."""


class _KeptParses:
    """The last parse of each file, the least recently used out first past *max_bytes* of source."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._held: OrderedDict[str, tuple[bytes, Any]] = OrderedDict()
        self._bytes = self._hits = self._misses = 0
        self._lock = threading.Lock()

    def load(self, raw: bytes, name: str, *, keep: bool = True) -> Any:
        """Return a copy of what *raw* holds, keeping its parse for the next call if *keep*."""
        with self._lock:
            held = self._held.get(name)
            if held is not None and held[0] == raw:
                self._held.move_to_end(name)
                self._hits += 1
            else:
                held = None
                self._misses += 1
        if held is not None:
            return copy.deepcopy(held[1])
        data = yaml_load_bytes(raw, name)
        if keep and len(raw) <= self._max_bytes:
            self._keep(raw, name, copy.deepcopy(data))
        return data

    def _keep(self, raw: bytes, name: str, data: Any) -> None:
        with self._lock:
            if (old := self._held.pop(name, None)) is not None:
                self._bytes -= _charge(old[0])
            self._held[name] = (raw, data)
            self._bytes += _charge(raw)
            while self._bytes > self._max_bytes:
                _, (evicted, _) = self._held.popitem(last=False)
                self._bytes -= _charge(evicted)

    def cache_clear(self) -> None:
        """Drop every parse."""
        with self._lock:
            self._held.clear()
            self._bytes = self._hits = self._misses = 0

    def cache_info(self) -> _CacheInfo:  # noqa: V105
        """Return the counts a functools cache gives, with its size in files and no maximum."""
        with self._lock:
            return _CacheInfo(self._hits, self._misses, None, len(self._held))


def _charge(raw: bytes) -> int:
    return max(len(raw), _PARSED_MIN_CHARGE)


_PARSED_MAX_BYTES = 4 * 1024 * 1024
"""Source bytes of the files :func:`yaml_load_cached` keeps.

A parse holds about 12 times its source, so this keeps the cache near 50 MiB.
"""

_PARSED_MAX_FILE_BYTES = 16 * 1024
"""Larger files are parsed every time."""

_parsed = _KeptParses(_PARSED_MAX_BYTES)


def yaml_load_cached(source: str | Path) -> Any:
    """Load YAML from a file, reusing the last parse while the file is unchanged.

    Every call reads the file, and the kept parse is reused only when the bytes match
    the ones it was parsed from. File timestamps tick coarsely and can be set back, so
    they never decide it. Files up to 16 KiB are kept, 4 MiB of them in all.
    Each caller gets its own copy, so mutating the result never reaches the cache.

    Args:
        source: Path to the YAML file

    Returns:
        Parsed YAML content

    Raises:
        YAMLError: If the YAML is invalid
        FileNotFoundError: If the file doesn't exist
    """
    path = Path(source)
    if path.stat().st_size > _PARSED_MAX_FILE_BYTES:
        return yaml_load(path)
    raw = path.read_bytes()
    # An anchor lets aliases expand a small file far past its charged size.
    keep = len(raw) <= _PARSED_MAX_FILE_BYTES and b"&" not in raw
    return _parsed.load(raw, str(path), keep=keep)


def yaml_load_bytes(raw: bytes, name: str) -> Any:
    """Load YAML from a file's bytes, naming it *name* in errors.

    Raises:
        YAMLError: If the YAML is invalid, or its aliases loop or expand past the budget
        UnicodeDecodeError: If it isn't UTF-8
    """
    return _safe_load(raw.decode("utf-8"), name)


class _NeedsRuamelError(Exception):
    """A document libyaml might read otherwise than ruamel does."""


# The parsers part on tabs, odd line breaks, a BOM, directives, "..." and spaces-only lines, and a block header's "#".
_PARSERS_DIFFER = re.compile(
    "[\t\x85\u2028\u2029\ufeff]|\r(?!\n)|^%|^[.]{3}|^ +\r?$|[|>][-+0-9]*#", re.MULTILINE
)

# What a YAML 1.2 plain scalar can be besides a string, by ruamel's own patterns.
_TYPED = tuple(pattern for version, _, pattern, _ in implicit_resolvers if (1, 2) in version)
_NULLS = frozenset({"", "~", "null", "Null", "NULL"})
_BOOLS = {
    "true": True,
    "True": True,
    "TRUE": True,
    "false": False,
    "False": False,
    "FALSE": False,
}
_DECIMAL = re.compile(r"0|-?[1-9][0-9]*")


def _scalar(event: yaml.ScalarEvent) -> Any:
    if event.anchor or event.tag:
        raise _NeedsRuamelError
    value = event.value
    if not event.implicit[0]:  # quoted or a block, so a string
        return value
    if not any(pattern.match(value) for pattern in _TYPED):
        return value
    if value in _NULLS:
        return None
    if value in _BOOLS:
        return _BOOLS[value]
    if _DECIMAL.fullmatch(value):
        return int(value)
    raise _NeedsRuamelError


def _libyaml_load(text: str) -> Any:
    """Build *text*'s document from libyaml's events, where only one reading is possible."""
    if _PARSERS_DIFFER.search(text):
        raise _NeedsRuamelError
    documents: list[Any] = []
    # Each open collection's items, a mapping's as key, value, key, value.
    nested: list[list[Any]] = [documents]
    flow_depth = 0
    for event in yaml.parse(text, Loader=yaml.CSafeLoader):
        if isinstance(event, yaml.ScalarEvent):
            nested[-1].append(_scalar(event))
        elif isinstance(event, yaml.CollectionStartEvent):
            if event.anchor or event.tag or len(nested) > _MOST_NESTED:
                raise _NeedsRuamelError
            flow_depth += bool(event.flow_style)  # what a flow collection holds is flow too
            nested.append([])
        elif isinstance(event, yaml.CollectionEndEvent):
            items = nested.pop()
            if flow_depth:
                if items:  # flow context is where the two scanners part
                    raise _NeedsRuamelError
                flow_depth -= 1
            if isinstance(event, yaml.SequenceEndEvent):
                nested[-1].append(items)
                continue
            keys = items[::2]
            found = dict(zip(keys, items[1::2], strict=True))
            if len(found) != len(keys):
                raise _NeedsRuamelError
            nested[-1].append(found)
        elif isinstance(event, yaml.AliasEvent):
            raise _NeedsRuamelError
    # A scalar or list at the root is rare, and a block scalar there reads two ways.
    if len(documents) != 1 or not isinstance(documents[0], dict):
        raise _NeedsRuamelError
    return documents[0]


def yaml_load_stored(raw: bytes, name: str) -> Any:
    """:func:`yaml_load_bytes`, many times faster for the plain YAML the engine writes.

    libyaml reads a file only where it gives what ruamel would, and ruamel reads the
    rest, so what is accepted and every error stay ruamel's.

    Raises:
        YAMLError: If the YAML is invalid, or its aliases loop or expand past the budget
        UnicodeDecodeError: If it isn't UTF-8
    """
    if yaml.__with_libyaml__:
        try:
            return _libyaml_load(raw.decode("utf-8"))
        except _NeedsRuamelError, yaml.YAMLError, TypeError, ValueError:
            pass  # ruamel reads it, and words what is wrong with it
    return yaml_load_bytes(raw, name)


_scoped_parses: ContextVar[dict[bytes, Any] | None] = ContextVar("yaml_scoped_parses", default=None)


@contextmanager
def yaml_parse_scope() -> Generator[None]:
    """Let :func:`yaml_load_scoped` reuse parses until the block exits.

    A parse is kept by the bytes it came from, and a write verified inside the block
    keeps its own. A nested block shares the outermost one, and its parses are
    dropped when that one exits.
    """
    if _scoped_parses.get() is not None:
        yield
        return
    token = _scoped_parses.set({})
    try:
        yield
    finally:
        _scoped_parses.reset(token)


def yaml_load_scoped(source: str | Path) -> Any:
    """Load YAML from a file, reusing its parse inside a :func:`yaml_parse_scope`.

    The parse is reused only while the file's bytes match the ones it was parsed
    from, and each caller gets its own copy. Outside a scope this is :func:`yaml_load`.
    """
    parses = _scoped_parses.get()
    if parses is None:
        return yaml_load(source)
    path = Path(source)
    raw = path.read_bytes()
    if raw in parses:
        return copy.deepcopy(parses[raw])
    data = yaml_load_stored(raw, str(path))
    parses[raw] = copy.deepcopy(data)
    return data


_SCHEMAS_MAX_BYTES = 8 * 1024 * 1024
"""Source bytes of the files :func:`yaml_load_kept` keeps, at about 7 bytes of memory each.

The bundled pack's four sources read 0.3 MB of schemas, and the largest file shipped is 0.5 MB.
"""

_schemas = reseed_clears(_KeptParses(_SCHEMAS_MAX_BYTES))


def yaml_load_kept(source: str | Path) -> Any:
    """Load YAML from a file of any size, keeping the parse while the file holds the same bytes.

    For the few files an engine reads on most requests, such as its schema tree.
    The least recently used go first past 8 MiB of source, and a re-seed drops them all.
    Each caller gets its own copy.

    Args:
        source: Path to the YAML file

    Returns:
        Parsed YAML content

    Raises:
        YAMLError: If the YAML is invalid, or its aliases loop or expand past the budget
        FileNotFoundError: If the file doesn't exist
    """
    path = Path(source)
    return _schemas.load(path.read_bytes(), str(path))


def yaml_load_string_scoped(content: str) -> Any:
    """Load YAML from a string, sharing the parses of a :func:`yaml_parse_scope`."""
    parses = _scoped_parses.get()
    if parses is None:
        return yaml_load_string(content)
    raw = content.encode()
    if raw not in parses:
        parses[raw] = yaml_load_string(content)
    return copy.deepcopy(parses[raw])


def yaml_load_string(content: str) -> Any:
    """Load YAML from a string.

    Args:
        content: YAML string content

    Returns:
        Parsed YAML content

    Raises:
        YAMLError: If the YAML is invalid, or its aliases loop or expand past the budget
    """
    return _safe_load(content, "<string>")


class YamlWriteError(YAMLError):
    """A write refused because its data did not dump, or its YAML does not read back as it.

    Attributes:
        reason: ``dump`` or ``verify`` (see :data:`dfe_engine.yaml_health.FailureReason`).
        target: The file or deploy-repo path that kept its old content, or None for a string.
    """

    def __init__(self, reason: FailureReason, target: str | None, error: str) -> None:
        super().__init__(f"refused to write {target or 'a YAML string'}: {reason} failed ({error})")
        self.reason = reason
        self.target = target


def same_data(written: Any, read: Any) -> bool:
    """Whether YAML that read back as *read* holds the data *written*.

    A tuple reads back as a list and NaN never equals itself, so both compare by content.
    The walk is iterative: the data may nest as deep as the writer itself managed.
    """
    pending = [(written, read)]
    while pending:
        left, right = pending.pop()
        if isinstance(left, Mapping):
            if not isinstance(right, Mapping) or left.keys() != right.keys():
                return False
            pending.extend((left[key], right[key]) for key in left)
        elif isinstance(left, list | tuple):
            if not isinstance(right, list) or len(left) != len(right):
                return False
            pending.extend(zip(left, right, strict=True))
        elif isinstance(left, float) and math.isnan(left):
            if not (isinstance(right, float) and math.isnan(right)):
                return False
        elif left != right:
            return False
    return True


def _refusal(reason: FailureReason, target: str | None, error: str) -> YamlWriteError:
    """Log, count and record a refused write, and return the error to raise."""
    logger.error(
        "YAML write refused; the old content is kept", target=target, reason=reason, error=error
    )
    write_health().refused(target, reason, error)
    return YamlWriteError(reason, target, error)


class _UnkeptError(Exception):
    """Data that YAML does not give back, and the write step that shows it."""

    def __init__(self, reason: FailureReason, error: str) -> None:
        super().__init__(error)
        self.reason: FailureReason = reason
        self.error = error


def _round_trip(data: Any) -> tuple[str, bytes, Any]:
    """*data* as YAML text that reads back as *data*, its UTF-8 form, and what it reads back as.

    Raises:
        _UnkeptError: The dump raised, or its text does not read back as *data*.
    """
    stream = StringIO()
    try:
        _rt().dump(data, stream)
    except BaseException as exc:
        # A failed dump leaves ruamel's document open. Every later dump on the thread writes nothing.
        _local.rt = None
        if not isinstance(exc, Exception):
            raise
        # The type only: an exception message can quote the data, and some of it is secret.
        raise _UnkeptError("dump", type(exc).__name__) from exc
    text = stream.getvalue()
    try:
        raw = text.encode("utf-8")
        read = yaml_load_string(text)
    except (YAMLError, UnicodeEncodeError) as exc:
        raise _UnkeptError("verify", type(exc).__name__) from exc
    if not same_data(data, read):
        raise _UnkeptError("verify", "does not read back as the data")
    return text, raw, read


def yaml_keeps(data: Any) -> bool:
    """Whether a YAML write of *data* would go through, asked without counting a refusal."""
    try:
        _round_trip(data)
    except _UnkeptError:
        return False
    return True


def _verified_text(data: Any, target: str | None) -> str:
    """*data* as YAML text that reads back as *data* and encodes as UTF-8.

    Raises:
        YamlWriteError: The dump raised, or its text does not read back as *data*.
    """
    try:
        text, raw, read = _round_trip(data)
    except _UnkeptError as exc:
        raise _refusal(exc.reason, target, exc.error) from exc.__cause__
    if (parses := _scoped_parses.get()) is not None:
        parses[raw] = read  # Nothing else holds it, and every hit is copied.
    return text


def yaml_fault(content: str) -> str:
    """The key or line that stops *content* loading, with no value from it, or empty when it loads.

    A parser's message can quote the content, and some of it is secret.
    """
    try:
        yaml_load_string(content)
    except YamlLimitError:
        return "it nests too deep, or its aliases loop or expand too far"
    except Exception as exc:
        if (mark := getattr(exc, "problem_mark", None)) is not None:
            return f"line {mark.line + 1} is not valid"
    else:
        return ""
    where = "its content is not valid"
    try:
        node = YAML(typ="safe").compose(StringIO(content))
        entered: set[int] = set()
        while isinstance(node, MappingNode):
            entered.add(id(node))  # an alias can lead back to a mapping that holds it
            node, where = _unbuildable(node, entered) or (None, where)
    except Exception:
        return where
    return where


_KEY_NAME = re.compile(r"[\w.-]{1,64}")


def _unbuildable(mapping: MappingNode, entered: set[int]) -> tuple[Any, str] | None:
    """The first value in *mapping* that can't be built, and words for the key it is under."""
    for key, value in mapping.value:
        if id(value) in entered:
            continue
        builder = YAML(typ="safe")
        builder.Constructor = _BoundedConstructor  # noqa: V101
        try:
            builder.constructor.construct_object(value, deep=True)
        except Exception:
            named = isinstance(key, ScalarNode) and _KEY_NAME.fullmatch(key.value)
            return value, f"the value of {key.value if named else 'a key'} is not valid"
    return None


def check_yaml_keeps(text: str) -> str:
    """*text*, when it has a UTF-8 form and a YAML file gives it back unchanged.

    Raises:
        ValueError: *text* is not such a text.
    """
    # YAML escapes a lone surrogate and gives it back, but it has no UTF-8 form for an answer.
    has_utf8 = not any("\ud800" <= char <= "\udfff" for char in text)
    if not (has_utf8 and yaml_keeps({"text": text})):
        raise ValueError("must not contain a character that can't be stored, such as U+0085")
    return text


def contained_yaml_file(directory: str | Path, name: str) -> Path | None:
    """The file a store keeps *name* in, ``<directory>/<name>.yaml``, or None outside it.

    Symlinks are followed, so a link inside the directory cannot carry a read or a
    write out of it, and an absolute or ``..`` name resolves elsewhere and is refused.
    ``realpath`` with a ``startswith`` guard is the containment form CodeQL's
    path-injection query recognises, so the check also reads as one to the scanner.

    Args:
        directory: The store's directory.
        name: The stored name, often straight off a request.

    Returns:
        The resolved file path, or None when it would sit outside *directory*.
    """
    root = os.path.realpath(directory)
    try:
        target = os.path.realpath(os.path.join(root, f"{name}.yaml"))
    except ValueError:
        return None
    if not target.startswith(root + os.sep):
        return None
    return Path(target)


def yaml_dump(data: Any, dest: str | Path) -> None:
    """Dump data to a YAML file, ATOMICALLY, refusing YAML that does not read back.

    The text is read back and compared with *data* before anything touches the
    destination. It then goes to a temp file in the destination directory that
    os.replace()s the target, so a concurrent reader always sees either the complete
    old file or the complete new one - never a partial or doubled write.

    Args:
        data: Data to serialize
        dest: Path to the output file

    Raises:
        YamlWriteError: The data did not dump, or its YAML does not read back as it.
            The destination keeps its old content.
    """
    with yaml_staged(data, dest) as place:
        place()


@contextmanager
def yaml_staged(data: Any, dest: str | Path) -> Generator[Callable[[], None]]:
    """Write *data* beside *dest*, and yield the call that moves it into place.

    A block that does not make that call leaves *dest* as it was.

    Raises:
        YamlWriteError: As :func:`yaml_dump`.
        OSError: The disk refused the write, before the block runs.
    """
    path = Path(dest)
    target = str(path)
    text = _verified_text(data, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())

        def place() -> None:
            os.replace(tmp_name, path)
            write_health().written(target)

        yield place
    finally:
        # Never leave a stray temp file behind. A placed one is already gone.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def yaml_dump_string(data: Any, *, target: str | None = None) -> str:
    """Dump data to a YAML string that reads back as the data.

    Args:
        data: Data to serialize
        target: Where the caller will store the text. A refusal leaves it degraded,
            and a clean dump clears it. None when the text is not stored.

    Returns:
        YAML string representation

    Raises:
        YamlWriteError: The data did not dump, or its YAML does not read back as it.
    """
    text = _verified_text(data, target)
    if target is not None:
        write_health().written(target)
    return text


def block_scalar_safe(text: str) -> bool:
    """Whether ``text`` round-trips through a ``|`` block scalar unchanged.

    A block scalar cannot represent a carriage return, cannot end a line in
    whitespace, and takes its indentation from the first non-empty line - so
    content whose first line is indented further than a later one silently
    terminates the block early and the remainder parses as sibling YAML.
    """
    if "\r" in text:
        return False
    lines = text.split("\n")
    if any(line != line.rstrip() for line in lines):
        return False
    first = next((line for line in lines if line.strip()), "")
    return not (first[:1].isspace())


def literal_block(text: str) -> LiteralScalarString | str:
    r"""Emit ``text`` as a ``|`` block scalar where that is safe, else unchanged.

    A block scalar keeps a file body readable in a diff instead of collapsing it
    into one quoted line of ``\n`` escapes. Content the block form would corrupt
    is returned as a plain string so the emitter quotes it instead: correctness
    outranks the nicer diff, and forcing the block form on unsafe content lets a
    file body break out of its own scalar and forge sibling keys.

    Args:
        text: The content to emit.

    Returns:
        The content, tagged for block style only when that is lossless.
    """
    if not text or not block_scalar_safe(text):
        return text
    return LiteralScalarString(text if text.endswith("\n") else text + "\n")


def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* into *base*, mutating *base* in-place.

    - dicts: merge recursively
    - lists: the override's list replaces the base's wholesale, as Helm does
    - sets:  union
    - type mismatch or non-container: override wins

    A list is replaced rather than appended because whoever sets one expects
    exactly that list back, and a merge re-run over its own output stays idempotent.
    """
    for key, nxt in override.items():
        if key not in base:
            base[key] = nxt
            continue
        prev = base[key]
        if isinstance(prev, dict) and isinstance(nxt, dict):
            deep_merge(prev, nxt)
        elif isinstance(prev, list) and isinstance(nxt, list):
            base[key] = nxt
        elif isinstance(prev, set) and isinstance(nxt, set):
            prev |= nxt
        else:
            base[key] = nxt
    return base
