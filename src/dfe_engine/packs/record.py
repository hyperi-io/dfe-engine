#  Project:      dfe-engine
#  File:         packs/record.py
#  Purpose:      What a pack wrote to the deploy repo, and whether it was edited since
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The install record of a pack, ``packs/<name>.yaml`` in the deploy repo.

The record is what says which pack owns an object. Each object's hash was taken from what
the pack wrote, so an object that no longer matches it was edited by an operator.
"""

import copy
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from dfe_engine.gitcrud.engine import (
    GitCrud,
    ResourceNotFoundError,
    del_path,
    get_path,
    printable_name,
)
from dfe_engine.packs.manifest import CONTENT_DIRECTORIES, AppNeed
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

RECORD_CLASS = "packs"
OVERLAY_CLASS = "helmvars"

type Ref = tuple[str, str]
"""An object: its kind and its id."""


class OwnedObject(BaseModel):
    """One object a pack wrote."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(description="The object's kind, such as sources or console/dashboards")
    id: str = Field(min_length=1, description="The object's name")
    hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(
        description="SHA-256 of what the pack wrote"
    )

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        if value not in CONTENT_DIRECTORIES and value != OVERLAY_CLASS:
            raise ValueError(f"{value!r} is not a kind of object a pack writes")
        return value


class ConsoleObject(BaseModel):
    """A dashboard or saved search as installed, which the deploy repo holds nowhere else."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str
    id: str
    doc: dict[str, Any]

    @field_validator("doc")
    @classmethod
    def _hashable(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            canonical(value)
        except TypeError as exc:
            raise ValueError("a mapping's keys are of types that can't be ordered") from exc
        return value


class InstallRecord(BaseModel):
    """One installed pack.

    A record cut short is no record: a remove would leave its objects behind, and the
    console would lose what it holds.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    version: str
    orgs: tuple[str, ...]
    parameters: dict[str, Any] = Field(default_factory=dict)
    needs: tuple[str, ...] = ()
    apps: tuple[AppNeed, ...] = ()
    objects: tuple[OwnedObject, ...]
    # Required, as both follow the objects: a file cut off among those has neither.
    console: tuple[ConsoleObject, ...]
    lost_sources: tuple[str, ...] = Field(
        description="Sources read by console items of the pack left out for want of one",
    )

    @field_validator("objects")
    @classmethod
    def _listed_once(cls, value: tuple[OwnedObject, ...]) -> tuple[OwnedObject, ...]:
        if len({(owned.kind, owned.id) for owned in value}) != len(value):
            raise ValueError("an object is listed twice")
        return value

    @model_validator(mode="after")
    def _lists_something(self) -> Self:
        if not self.objects and not self.lost_sources:
            raise ValueError("it lists no object")
        return self

    @model_validator(mode="after")
    def _console_is_whole(self) -> Self:
        listed = sorted(ref for ref in self.hashes if ref[0].startswith("console/"))
        if sorted((held.kind, held.id) for held in self.console) != listed:
            raise ValueError("its console content isn't what its objects list")
        return self

    @property
    def hashes(self) -> dict[Ref, str]:
        """Each owned object's hash, by kind and id."""
        return {(owned.kind, owned.id): owned.hash for owned in self.objects}

    def to_doc(self) -> dict[str, Any]:
        """Return the record as its file holds it."""
        return self.model_dump(mode="json")

    @classmethod
    def read(cls, crud: GitCrud, name: str) -> Self:
        """Read the record of the pack *name*.

        Raises:
            ResourceNotFoundError: There is none.
            ValueError: Or another of ``STORED_YAML_ERRORS``: it isn't a record of that pack.
        """
        return cls.parse(name, crud.get(RECORD_CLASS, name))

    @classmethod
    def parse(cls, name: str, doc: Mapping[str, Any]) -> Self:
        """Return *doc* as the record of the pack *name*.

        Raises:
            ValueError: It isn't a record of that pack.
        """
        record = cls.model_validate(doc)
        if record.name != name:
            raise ValueError(f"it is the record of {record.name!r}")
        return record


class UnreadableRecordError(ValueError):
    """An install record that no longer parses, so what its pack owns is unknown."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"packs/{printable_name(name)}.yaml in the deploy repo is not a valid install record: "
            "fix it there"
        )


@dataclass(frozen=True, slots=True)
class StoredRecords:
    """Every install record, and the ones that don't parse.

    Attributes:
        good: Each record that parses, by pack name.
        broken: Why each of the others can't be used, by pack name.
    """

    good: dict[str, InstallRecord]
    broken: dict[str, UnreadableRecordError]


def scan_records(crud: GitCrud) -> StoredRecords:
    """Read every install record from one revision.

    Raises:
        UnreadableResourceError: The directory of them is there and can't be listed.
    """
    good: dict[str, InstallRecord] = {}
    broken: dict[str, UnreadableRecordError] = {}
    with crud.reading():
        for name in crud.list(RECORD_CLASS):
            try:
                good[name] = InstallRecord.read(crud, name)
            except STORED_YAML_ERRORS:
                broken[name] = UnreadableRecordError(name)
    return StoredRecords(good, broken)


def _record_file(name: str, doc: dict) -> InstallRecord:
    return InstallRecord.parse(name, doc)


def take_records(crud: GitCrud) -> Callable[[], dict[str, InstallRecord]]:
    """Copy every install record now, and return what gives those that parse, by pack name.

    A parse is kept until the record's bytes change. Call what it returns outside
    :meth:`GitCrud.reading`, and change none of the records, which every reader shares.
    """
    with crud.reading():
        names = [name for name in crud.list(RECORD_CLASS) if crud.can_name(RECORD_CLASS, name)]
        held = crud.taken(RECORD_CLASS, names, _record_file)

    def parse() -> dict[str, InstallRecord]:
        return {name: found for name, found in held().items() if isinstance(found, InstallRecord)}

    return parse


def damaged_records(crud: GitCrud) -> list[Path]:
    """Return the file of each install record that doesn't parse."""
    directory = crud.repo_path / crud.resource_class(RECORD_CLASS).directory
    return [directory / f"{name}.yaml" for name in scan_records(crud).broken]


def read_records(crud: GitCrud) -> dict[str, InstallRecord]:
    """Read every install record, by pack name.

    Raises:
        UnreadableRecordError: A record does not parse.
    """
    found = scan_records(crud)
    for problem in found.broken.values():
        raise problem
    return found.good


def shared_objects(records: Mapping[str, InstallRecord]) -> list[str]:
    """Return one line for each object that more than one record names, in any case.

    Two reviews that each install a pack can both merge, since neither changes a file of
    the other.
    """
    holders: dict[Ref, list[str]] = {}
    for name, record in sorted(records.items()):
        for kind, object_id in record.hashes:
            # Console content is each pack's own copy, and an app's overlay is meant to be shared.
            if kind in CONTENT_DIRECTORIES and not kind.startswith("console/"):
                holders.setdefault((kind, object_id.casefold()), []).append(name)
    return [
        f"{kind}/{name} is in the packs {' and '.join(names)}: remove all but one of them"
        for (kind, name), names in sorted(holders.items())
        if len(names) > 1
    ]


@dataclass(frozen=True, slots=True)
class StoredObject:
    """An object as the deploy repo holds it.

    Attributes:
        doc: What its file holds, None where the file can't be read.
        hash: The hash of that, empty where the file can't be read.
    """

    doc: dict[str, Any] | None
    hash: str


def read_object(crud: GitCrud, ref: Ref, engine_paths: Sequence[str]) -> StoredObject | None:
    """Read one object, None where there is no such file.

    A file that can't be read was edited by hand, and matches no hash.
    """
    try:
        doc = crud.get(*ref)
        return StoredObject(doc, content_hash(doc, engine_paths))
    except ResourceNotFoundError:
        return None
    except STORED_YAML_ERRORS:
        return StoredObject(None, "")


def _content(doc: Mapping[str, Any], engine_paths: Sequence[str]) -> dict[str, Any]:
    """Return *doc* without what the engine writes into it by itself."""
    content = copy.deepcopy(dict(doc))
    for path in engine_paths:
        del_path(content, path)
        while (path := path.rpartition(".")[0]) and get_path(content, path) == {}:
            del_path(content, path)
    return content


def canonical(value: Any) -> str:
    """Return *value* as text in which ``1``, ``1.0`` and ``True`` differ and key order doesn't."""
    return json.dumps(value, sort_keys=True, default=str)


def content_hash(doc: Mapping[str, Any], engine_paths: Sequence[str]) -> str:
    """Hash the content of a stored doc, whatever order its keys are in.

    Args:
        doc: The doc as the deploy repo holds it.
        engine_paths: The dot-paths the engine writes by itself, which are no edit.
    """
    return hashlib.sha256(canonical(_content(doc, engine_paths)).encode()).hexdigest()


def _leaves(value: Any, path: tuple[str | int, ...] = ()) -> Iterator[tuple[Any, str]]:
    """Yield the path and the text of each leaf, an empty mapping or list being one."""
    if isinstance(value, Mapping) and value:
        for key, child in value.items():
            yield from _leaves(child, (*path, str(key)))
    elif isinstance(value, list) and value:
        for at, child in enumerate(value):
            yield from _leaves(child, (*path, at))
    elif path:
        yield path, canonical(value)


def differing_paths(
    mine: Mapping[str, Any], theirs: Mapping[str, Any], engine_paths: Sequence[str]
) -> tuple[str, ...]:
    """Return every dot-path at which two docs hold different content, sorted."""
    left, right = (dict(_leaves(_content(doc, engine_paths))) for doc in (mine, theirs))
    differing = {path for path in left.keys() | right.keys() if left.get(path) != right.get(path)}
    shown = (
        "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path)
        for path in differing
    )
    return tuple(sorted({text.removeprefix(".") for text in shown}))
