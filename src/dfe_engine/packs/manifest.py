#  Project:      dfe-engine
#  File:         packs/manifest.py
#  Purpose:      Read a pack folder, and fill its parameters into its content
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A pack on disk: its ``pack.yaml`` manifest, its content files and its parameters.

A pack is data alone. Any file that isn't YAML or JSON, any symlink and any directory
the format doesn't name makes the whole pack invalid, so none of it installs.
"""

import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from ruamel.yaml import YAMLError

from dfe_engine.masking import CREDENTIAL_REFERENCE_PREFIXES, credential_name
from dfe_engine.yaml_utils import check_yaml_keeps, yaml_load_string

MANIFEST_FILE = "pack.yaml"
# Limits of the format, so listing the packs never reads without bound.
MAX_FILE_BYTES = 1024 * 1024
MAX_PACK_BYTES = 8 * MAX_FILE_BYTES
MAX_DEPTH = 64

# Each content directory, and the key in its files that repeats the object's id.
# A console, feed or rule group file has no such key, so its id is the file's name.
CONTENT_DIRECTORIES: Mapping[str, str | None] = {
    "sources": "source",
    "rules": "name",
    "hunts": "name",
    "feeds": None,
    "rule_groups": None,
    "console/dashboards": None,
    "console/searches": None,
}

# The parameter the engine fills by itself, so no pack writes the database's name down.
DATA_DATABASE = "data_database"

# ``$${`` is a literal ``${``. A placeholder left open matches the last branch.
_PLACEHOLDER = re.compile(r"\$\$\{|\$\{([^${}]*)\}|\$\{")

PACK_NAME_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
PackName = Annotated[str, StringConstraints(pattern=PACK_NAME_PATTERN, max_length=64)]
_PackVersion = Annotated[
    str, StringConstraints(pattern=r"^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$", max_length=32)
]
_ParameterName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class PackError(ValueError):
    """A pack folder that can't be used, or parameters it doesn't take.

    Attributes:
        name: The pack.
        problems: Every reason, one phrase each.
    """

    def __init__(self, name: str, problems: Sequence[str]) -> None:
        super().__init__(f"pack {name!r}: {'; '.join(problems)}")
        self.name = name
        self.problems = list(problems)


class ParameterType(StrEnum):
    """What a parameter's value may be."""

    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    LIST = "list"
    ORG = "org"
    """One of the orgs the pack is installed for."""


# The types a credential can be given in, as a reference to where it is kept.
_TEXT = (ParameterType.STRING, ParameterType.LIST)

type ParameterValue = str | int | float | bool | list[str]

_READERS: Mapping[ParameterType, TypeAdapter[Any]] = {
    ParameterType.STRING: TypeAdapter(str),
    ParameterType.INTEGER: TypeAdapter(int),
    ParameterType.NUMBER: TypeAdapter(
        int | Annotated[float, Field(allow_inf_nan=False)],
    ),
    ParameterType.BOOLEAN: TypeAdapter(bool),
    ParameterType.LIST: TypeAdapter(list[str]),
    ParameterType.ORG: TypeAdapter(str),
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Parameter(_Strict):
    """One value the installer is asked for. With no default it must be given.

    A secret one takes a reference to where the credential is kept, because the value is
    committed to the deploy repo.
    """

    type: ParameterType
    description: _Text
    default: Any = None
    secret: bool = False

    @model_validator(mode="after")
    def _default_has_the_type(self) -> Self:
        if self.secret and self.type not in _TEXT:
            raise ValueError("a secret parameter is a string or a list")
        if self.default is not None:
            self.read(self.default)
        return self

    def read(self, value: Any) -> ParameterValue:
        """Check *value* against the declared type, converting nothing.

        Raises:
            ValueError: The value is of another type, can't be stored, or is a secret's
                own text where a reference to it belongs.
        """
        if self.secret and not all(
            isinstance(text, str) and text.startswith(CREDENTIAL_REFERENCE_PREFIXES)
            for text in (value if isinstance(value, list) else [value])
        ):
            prefixes = ", ".join(CREDENTIAL_REFERENCE_PREFIXES)
            raise ValueError(f"it takes a reference to a secret, starting with one of {prefixes}")
        try:
            read = _READERS[self.type].validate_python(value, strict=True)
        except ValidationError:
            raise ValueError(f"{value!r} is not of type {self.type}") from None
        for text in read if isinstance(read, list) else [read]:
            if isinstance(text, str):
                check_yaml_keeps(text)
        return read


class AppNeed(_Strict):
    """An app the pack needs, by its name in the app manifest.

    An app that runs once a source names the source it runs for.
    """

    app: _Text
    source: _Text | None = None


class Needs(_Strict):
    """What has to be there before the pack works."""

    dfe: str = ""
    packs: tuple[PackName, ...] = ()
    apps: tuple[AppNeed, ...] = ()

    @field_validator("dfe")
    @classmethod
    def _version_range(cls, value: str) -> str:
        try:
            SpecifierSet(value)
        except InvalidSpecifier as exc:
            raise ValueError(f"{value!r} is not a version range such as '>=1.2,<2'") from exc
        return value


class PackManifest(_Strict):
    """``pack.yaml``. An unknown key is refused."""

    name: PackName
    title: _Text
    version: _PackVersion
    summary: _Text
    licence: _Text
    needs: Needs = Field(default_factory=Needs)
    parameters: dict[_ParameterName, Parameter] = Field(default_factory=dict)
    covers: dict[str, tuple[_Text, ...]] = Field(
        default_factory=dict,
        description="The datasets each source takes. A * at the end stands for any ending",
    )

    @model_validator(mode="after")
    def _credentials_are_secret(self) -> Self:
        if DATA_DATABASE in self.parameters:
            raise ValueError(f"the engine fills {DATA_DATABASE!r} by itself")
        for name, parameter in self.parameters.items():
            if parameter.type in _TEXT and credential_name(name) and not parameter.secret:
                raise ValueError(f"parameter {name!r} holds a credential: mark it secret")
        return self

    @model_validator(mode="after")
    def _needs_another(self) -> Self:
        if self.name in self.needs.packs:
            raise ValueError("a pack can't need itself")
        return self


@dataclass(frozen=True, slots=True)
class PackItem:
    """One content file: the directory that says its kind, its id and its document."""

    kind: str
    name: str
    doc: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Pack:
    """A valid pack folder, its placeholders not yet filled."""

    manifest: PackManifest
    items: tuple[PackItem, ...]

    def given(self, sent: Mapping[str, Any]) -> dict[str, Any]:
        """Return the parameters *sent* with a value: null stands for the default.

        Raises:
            PackError: A name the pack doesn't declare, null or not.
        """
        unknown = sorted(set(sent) - set(self.manifest.parameters))
        if unknown:
            raise PackError(
                self.manifest.name, [f"it has no parameter {name!r}" for name in unknown]
            )
        return {name: value for name, value in sorted(sent.items()) if value is not None}

    def values(self, given: Mapping[str, Any]) -> dict[str, ParameterValue]:
        """Return every parameter's value: the one given, else its default.

        Raises:
            PackError: A name the pack doesn't declare, a value of the wrong type, or a
                parameter with no default that wasn't given.
        """
        declared = self.manifest.parameters
        problems = [f"it has no parameter {name!r}" for name in sorted(set(given) - set(declared))]
        values: dict[str, ParameterValue] = {}
        for name, parameter in declared.items():
            value = given.get(name)
            if value is None:
                value = parameter.default
            if value is None:
                problems.append(f"parameter {name!r} has no default, so it must be given")
                continue
            try:
                values[name] = parameter.read(value)
            except ValueError as exc:
                problems.append(f"parameter {name!r}: {exc}")
        if problems:
            raise PackError(self.manifest.name, problems)
        return values

    def filled(
        self, given: Mapping[str, Any], *, orgs: Sequence[str], database: str
    ) -> tuple[PackItem, ...]:
        """Return the pack's content with every placeholder filled.

        Args:
            given: The parameters set at install.
            orgs: The orgs it is installed for.
            database: The engine's data database, which fills :data:`DATA_DATABASE`.

        Raises:
            PackError: As :meth:`values`, or an org parameter names none of *orgs*.
        """
        values = self.values(given) | {DATA_DATABASE: database}
        outside = [
            f"parameter {name!r} names {values[name]!r}, which isn't an org the pack is for"
            for name, parameter in self.manifest.parameters.items()
            if parameter.type is ParameterType.ORG and values[name] not in orgs
        ]
        if outside:
            raise PackError(self.manifest.name, outside)
        return tuple(PackItem(i.kind, i.name, fill(i.doc, values)) for i in self.items)


def fill(value: Any, values: Mapping[str, ParameterValue]) -> Any:
    """Fill each ``${name}`` in the strings of *value* from *values*.

    A string that is one placeholder takes the value with its type. Inside longer text the
    value is written as text. Filled text is never read again, so a value can't name another.

    Raises:
        ValueError: A placeholder names no value, isn't closed, sits in a key, or puts a
            list inside text. Or a key isn't text.
    """
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise ValueError(f"key {key!r} isn't text, so put it in quotes")
            if _PLACEHOLDER.search(key):
                raise ValueError(f"key {key!r} holds a placeholder, and only values are filled")
        return {key: fill(child, values) for key, child in value.items()}
    if isinstance(value, list):
        return [fill(child, values) for child in value]
    if not isinstance(value, str):
        return value

    def look_up(match: re.Match[str]) -> ParameterValue:
        name = match[1]
        if name is None:
            raise ValueError(f"a placeholder is not closed in {value!r}")
        if name not in values:
            raise ValueError(f"placeholder {match[0]} names no parameter")
        return values[name]

    def as_text(match: re.Match[str]) -> str:
        if match[0] == "$${":
            return "${"
        found = look_up(match)
        if isinstance(found, list):
            raise ValueError(f"placeholder {match[0]} is a list, so it can't sit inside text")
        return str(found).lower() if isinstance(found, bool) else str(found)

    whole = _PLACEHOLDER.fullmatch(value)
    if whole is not None and whole[0] != "$${":
        return look_up(whole)
    return _PLACEHOLDER.sub(as_text, value)


def _content_files(root: Path, folder: Path, problems: list[str]) -> Iterator[Path]:
    """Yield every content file under *folder*, noting each entry the format has no place for."""
    for path in sorted(folder.iterdir()):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            problems.append(f"{relative} is a symlink")
        elif path.is_dir():
            if any(f"{known}/".startswith(f"{relative}/") for known in CONTENT_DIRECTORIES):
                yield from _content_files(root, path, problems)
            else:
                problems.append(f"{relative}/ is not a content directory")
        elif relative == MANIFEST_FILE:
            continue
        elif not path.is_file() or path.suffix not in {".yaml", ".json"}:
            problems.append(f"{relative} is not a .yaml or .json file")
        elif folder.relative_to(root).as_posix() not in CONTENT_DIRECTORIES:
            problems.append(f"{relative} is not in a content directory")
        else:
            yield path


def _keys_once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, refusing a key it gives twice, as the YAML reader does."""
    built = dict(pairs)
    if len(built) != len(pairs):
        repeated = sorted(k for k, times in Counter(key for key, _ in pairs).items() if times > 1)
        raise ValueError(f"it gives the key {', '.join(repeated)} twice")
    return built


def _depth(value: Any) -> int:
    """Return how many mappings and lists deep *value* nests, without recursing."""
    depth, level = 0, [value]
    while level := [child for child in level if isinstance(child, dict | list)]:
        depth += 1
        if depth > MAX_DEPTH:
            break
        level = [
            inner
            for child in level
            for inner in (child.values() if isinstance(child, dict) else child)
        ]
    return depth


def _read(path: Path) -> dict[str, Any]:
    """Read the mapping a content file holds.

    Raises:
        ValueError: The file is too big, is not UTF-8, does not parse, or holds no mapping.
    """
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"it is over {MAX_FILE_BYTES} bytes")
    text = path.read_text(encoding="utf-8")
    try:
        if path.suffix == ".json":
            doc = json.loads(text, object_pairs_hook=_keys_once)
        else:
            doc = yaml_load_string(text)
    except (YAMLError, TypeError) as exc:
        raise ValueError(str(exc)) from exc
    except RecursionError as exc:
        raise ValueError(f"it nests over {MAX_DEPTH} deep") from exc
    if _depth(doc) > MAX_DEPTH:
        raise ValueError(f"it nests over {MAX_DEPTH} deep")
    if not isinstance(doc, dict):
        raise ValueError("it does not hold a mapping")
    return doc


def _load_manifest(root: Path) -> PackManifest:
    manifest_file = root / MANIFEST_FILE
    if root.is_symlink() or manifest_file.is_symlink() or not manifest_file.is_file():
        raise PackError(
            root.name, ["a pack folder and its manifest are a real folder and a real file"]
        )
    try:
        manifest = PackManifest.model_validate(_read(manifest_file))
    except ValidationError as exc:
        faults = exc.errors(include_input=False, include_url=False)
        raise PackError(
            root.name,
            [f"{MANIFEST_FILE} {'.'.join(map(str, f['loc']))}: {f['msg']}" for f in faults],
        ) from exc
    except (OSError, ValueError) as exc:
        raise PackError(root.name, [f"{MANIFEST_FILE} can't be read: {exc}"]) from exc
    if manifest.name != root.name:
        raise PackError(root.name, [f"{MANIFEST_FILE} calls it {manifest.name!r}"])
    return manifest


def load_pack(root: Path) -> Pack:
    """Read and check the pack folder at *root*.

    Raises:
        PackError: The folder breaks the pack format. It lists every problem found.
    """
    manifest = _load_manifest(root)
    problems: list[str] = []
    items: dict[tuple[str, str], PackItem] = {}
    # Proves each placeholder can be filled, so what it is filled with doesn't matter.
    sample: dict[str, ParameterValue] = {
        name: [] if parameter.type is ParameterType.LIST else ""
        for name, parameter in manifest.parameters.items()
    } | {DATA_DATABASE: ""}
    try:
        files = list(_content_files(root, root, problems))
        size = sum(path.stat().st_size for path in [root / MANIFEST_FILE, *files])
    except OSError as exc:
        raise PackError(root.name, [*problems, f"it can't be read: {exc}"]) from exc
    if size > MAX_PACK_BYTES:
        raise PackError(root.name, [*problems, f"its files are over {MAX_PACK_BYTES} bytes"])
    for path in files:
        relative = path.relative_to(root).as_posix()
        kind = path.parent.relative_to(root).as_posix()
        try:
            doc = _read(path)
            fill(doc, sample)
        except (OSError, ValueError) as exc:
            problems.append(f"{relative}: {exc}")
            continue
        id_key = CONTENT_DIRECTORIES[kind]
        if id_key is not None and doc.get(id_key) != path.stem:
            problems.append(f"{relative}: its {id_key!r} is not the file's name")
        if (kind, path.stem.casefold()) in items:
            problems.append(f"{relative}: another file has the same name")
        items[kind, path.stem.casefold()] = PackItem(kind, path.stem, doc)
    sources = {item.name for item in items.values() if item.kind == "sources"}
    problems += [
        f"{MANIFEST_FILE} covers.{name}: the pack has no such source"
        for name in sorted(manifest.covers.keys() - sources)
    ]
    if not items and not problems:
        problems.append("it holds no content")
    if problems:
        raise PackError(root.name, problems)
    return Pack(manifest, tuple(items.values()))


def pack_names(root: Path) -> list[str]:
    """Return the name of each folder under *root* that holds a manifest, sorted."""
    return sorted(path.parent.name for path in root.glob(f"*/{MANIFEST_FILE}"))
