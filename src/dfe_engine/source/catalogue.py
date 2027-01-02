#  Project:      dfe-engine
#  File:         source/catalogue.py
#  Purpose:      The sources DFE ships ready to create, read from the installed dfe-schemas package
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The source catalogue, and the write body an entry compiles to on the intake chosen.

Each ``catalogue/<source>.yaml`` in dfe-schemas is the ``POST /sources`` body for the source, whose match rule the intake chosen replaces, plus a ``catalogue`` block the write model ignores. A directory directly under ``catalogue/`` is a tag. It is read from the installed wheel, never the seeded schemas volume, because the seed never deletes and an entry dropped from the catalogue would survive there.
"""

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

import dfe_schemas
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from scalo.logger import logger

from dfe_engine.appmgmt.catalogue import APP_CATALOGUE, transform_service
from dfe_engine.appmgmt.contract import ContractError, contract
from dfe_engine.manifest import ManifestError
from dfe_engine.source.flow import FlowError, resolve_flow
from dfe_engine.source.models import (
    SOURCE_LABEL_FIELD,
    CatalogueIntake,
    SourceMatch,
    SourceTransform,
    SourceWriteRequest,
    source_from_write,
    validate_source_name,
)
from dfe_engine.transport import SourceTransport

CATALOGUE_DIR = "catalogue"
"""The catalogue's directory under the dfe-schemas trees."""

UNTAGGED = "untagged"
"""The tag for catalogue files that sit in the catalogue root, not in a holding directory."""

INTAKES: frozenset[str] = frozenset(get_args(CatalogueIntake))

AGENT_INTAKE: CatalogueIntake = "hyperi_agent"
"""The intake whose shipper names the dataset: in :data:`AGENT_DATASET_FIELD`, :data:`AGENT_OTLP_DATASET_FIELDS` over OTLP or :data:`SYSLOG_MSGID_FIELD` over syslog."""

OWN_MATCH_INTAKES: frozenset[str] = frozenset(
    {"edge_integration_linux", "edge_integration_macos", "windows_event"}
)
"""The intakes whose shipper stamps no dataset, so the entry's own match names the fields it sends."""

DEFAULT_ORIGIN_ORDER: tuple[CatalogueIntake, ...] = (
    "fetcher",
    "beats",
    "hyperi_agent",
    "edge_integration_linux",
    "edge_integration_macos",
    "windows_event",
    "receiver",
)
"""The first of these an entry lists is its default intake.

Fetcher leads because the body carries the fetcher block exactly when it is an intake. Receiver is last because the shippers before it send fields a match can find, and the ``_source`` label a receiver source matches on is one no shipper sends.
"""

AGENT_DATASET_FIELD = "_tags.hyperi.dataset"
"""The field hyperi-agent stamps the ``<package>.<data_stream>`` dataset in."""

AGENT_OTLP_DATASET_FIELDS: tuple[str, str] = (
    "attributes.hyperi_dataset",
    "LogAttributes.hyperi_dataset",
)
"""The fields hyperi-agent's OTLP attribute lands in, in dfe-receiver's generic mode and its default one."""

SYSLOG_MSGID_FIELD = "msgid"
"""The field dfe-receiver puts an RFC 5424 MSGID in, where hyperi-agent sends the dataset.

A syslog record holds its tags inside the message text, which a match cannot read.
"""

BEATS_DATASET_FIELDS: tuple[str, str] = ("data_stream.dataset", "event.dataset")
"""The fields a Beats event carries its ``<package>.<data_stream>`` dataset in.

Elastic Agent stamps ``data_stream.dataset``. A plain Filebeat module event carries
``event.dataset`` and no ``data_stream``, so a beats source matches either field.
"""

TRANSFORM_CAPABILITY_KIND = "transform"
"""The capability-catalogue kind a transform app lists its compiled variants under, named for its engine."""

Availability = Literal["available", "missing_variant", "unknown"]
"""Whether the deployed transform ships a variant, with ``unknown`` kept apart from both answers."""

FILE_KEYS = frozenset(
    {
        "source",
        "display_name",
        "description",
        "match",
        "fetcher",
        "schema",
        "transform",
        "catalogue",
    }
)
"""The top-level keys a catalogue file may carry, so a key the write body would drop unread is refused."""

_held: SourceCatalogue | None = None
_HOLD_LOCK = threading.Lock()


class SourceCatalogueError(ManifestError):
    """Raised when the catalogue cannot be read or an entry cannot be used as asked."""


class _CatalogueBlock(BaseModel):
    """The ``catalogue`` block beside a file's write body, typed strictly."""

    model_config = ConfigDict(extra="ignore", strict=True)

    package: str
    data_stream: str
    datasets: list[Annotated[str, Field(pattern=r"\S")]] | None = Field(default=None, min_length=1)
    intakes: list[CatalogueIntake] = Field(min_length=1)
    variants: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _one_list_of_datasets(cls, data: Any) -> Any:
        """Refuse ``dataset`` beside ``datasets``, because one of them would be dropped unread."""
        if isinstance(data, dict) and "dataset" in data and "datasets" in data:
            raise ValueError("it names both dataset and datasets, and takes datasets alone")
        return data


@dataclass(frozen=True, slots=True)
class CatalogueEntry:
    """One catalogue file: the write body for its default intake, and its catalogue block."""

    name: str
    """The source name the entry creates, which is also its file name."""

    tag: str
    """The holding directory this file lives in. ``untagged`` when it sits in the catalogue root."""

    request: SourceWriteRequest
    """The body as the file carries it, on the default intake."""

    package: str
    data_stream: str

    datasets: tuple[str, ...]
    """Every dataset the source takes from Beats and hyperi-agent, :attr:`dataset` alone unless the file lists some."""

    intakes: tuple[CatalogueIntake, ...]
    """Every way the data can arrive, in the order the file lists them."""

    variants: tuple[str, ...]
    """Every compiled transform variant for the source, the body's first."""

    @property
    def dataset(self) -> str:
        """``<package>.<data_stream>``, which names the entry whether or not it lists ``datasets``."""
        return f"{self.package}.{self.data_stream}"

    @property
    def default_intake(self) -> CatalogueIntake:
        """The first of :data:`DEFAULT_ORIGIN_ORDER` the entry lists."""
        return next(intake for intake in DEFAULT_ORIGIN_ORDER if intake in self.intakes)


@dataclass(frozen=True, slots=True)
class SourceCatalogue:
    """Every entry the catalogue directory holds, by name, in name order."""

    directory: Path
    entries: dict[str, CatalogueEntry]

    def entry(self, *, name: str) -> CatalogueEntry:
        """One entry by name, or a refusal naming it."""
        try:
            return self.entries[name]
        except KeyError:
            raise SourceCatalogueError(f"no catalogue entry named {name!r}") from None


@dataclass(frozen=True, slots=True)
class CatalogueTag:
    """One holding directory as the console lists it."""

    id: str
    """The directory name, which is the tag key."""

    name: str
    """The name the console shows."""

    description: str
    """What the tag groups."""


@dataclass(frozen=True, slots=True)
class VariantAvailability:
    """Whether the deployed transform ships a variant, and the reason for the answer."""

    state: Availability
    reason: str


def _entry_from(*, path: Path, tag: str) -> CatalogueEntry:
    """Read one catalogue file, refusing one that breaks the rules the compiler depends on."""
    try:
        doc = _parse(libyaml=yaml.__with_libyaml__, text=path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise SourceCatalogueError(f"it is not readable YAML: {exc}") from exc
    if not (isinstance(doc, dict)):
        raise SourceCatalogueError("it is not a mapping")
    unknown = sorted(str(key) for key in doc if key not in FILE_KEYS)
    if unknown:
        raise SourceCatalogueError(
            f"it carries key(s) a catalogue file does not take: {', '.join(unknown)}"
        )
    block = doc.pop("catalogue", None)
    if not (isinstance(block, dict)):
        raise SourceCatalogueError("it carries no 'catalogue' mapping")
    listed = block.get("intakes")
    block = _with_known_intakes(block=block, name=path.stem)
    try:
        catalogue = _CatalogueBlock.model_validate(block)
    except ValidationError as exc:
        raise SourceCatalogueError(
            f"its catalogue block is not valid: {_validation_text(exc=exc)}"
        ) from exc
    try:
        request = SourceWriteRequest.model_validate(doc)
    except ValidationError as exc:
        raise SourceCatalogueError(
            f"it is not a source write body: {_validation_text(exc=exc)}"
        ) from exc
    if request.source != path.stem:
        raise SourceCatalogueError(f"it creates source {request.source!r}, not its file name")
    # Fetcher is only ever the default origin, so the body carries one exactly when it is an intake.
    if ("fetcher" in catalogue.intakes) != (request.fetcher is not None):
        raise SourceCatalogueError("it must carry fetcher exactly when fetcher is an intake")
    if request.transform is not None and not (catalogue.variants):
        raise SourceCatalogueError("its catalogue block lists no variants for its transform")
    if listed == ["receiver"]:
        _require_shipper_match(match=request.match)
    elif catalogue.intakes == ["receiver"]:
        # Its match is for an intake left out, so the receiver tests the source label.
        request = request.model_copy(update={"match": None})
    unnamed = sorted(OWN_MATCH_INTAKES.intersection(catalogue.intakes))
    if unnamed and request.match is None:
        raise SourceCatalogueError(
            f"its body must carry the match for {', '.join(unnamed)}, which sends no dataset"
        )
    return CatalogueEntry(
        data_stream=catalogue.data_stream,
        datasets=tuple(catalogue.datasets or [f"{catalogue.package}.{catalogue.data_stream}"]),
        intakes=tuple(catalogue.intakes),
        name=path.stem,
        package=catalogue.package,
        request=request,
        tag=tag,
        variants=tuple(catalogue.variants) if request.transform is not None else (),
    )


def _with_known_intakes(*, block: dict[str, Any], name: str) -> dict[str, Any]:
    """*block* with the intakes this engine knows, warning of each of entry *name*'s it doesn't.

    A newer dfe-schemas can list one, and the entry's other intakes still work.
    """
    listed = block.get("intakes")
    if not isinstance(listed, list):
        return block
    unknown = [intake for intake in listed if isinstance(intake, str) and intake not in INTAKES]
    if not unknown:
        return block
    if len(unknown) == len(listed):
        raise SourceCatalogueError(f"this engine knows none of its intakes: {', '.join(unknown)}")
    for intake in unknown:
        logger.warning(
            "Catalogue entry lists an intake this engine does not know, so it is offered without it",
            entry=name,
            intake=intake,
        )
    return {**block, "intakes": [intake for intake in listed if intake not in unknown]}


def _require_shipper_match(*, match: SourceMatch | None) -> None:
    """Refuse a receiver-only entry whose match is not one ``equals`` test on a field.

    Nothing else supplies the match of an entry that arrives by the receiver alone, so it
    names a field the shipper sends.
    """
    if match is None or not match.is_test or match.operator != "equals" or match.negate:
        raise SourceCatalogueError(
            "its receiver-only body must carry a match of one equals test on a field the shipper sends"
        )


def _one_of(*, field: str, values: Sequence[str]) -> dict[str, Any]:
    """The test that *field* is one of *values*.

    Several are "not (none of them)", because an ``any`` compiles to a receiver row for each.
    """
    if len(values) == 1:
        return {"field": field, "operator": "equals", "value": values[0]}
    none_of = [{"field": field, "operator": "not_equals", "value": value} for value in values]
    return {"all": none_of, "negate": True}


def _match_for(*, entry: CatalogueEntry, intake: str, source: str) -> dict[str, Any]:
    """The receiver match a non-fetcher intake gives the source."""
    if intake == "beats":
        return {
            "any": [_one_of(field=field, values=entry.datasets) for field in BEATS_DATASET_FIELDS]
        }
    if intake in OWN_MATCH_INTAKES and entry.request.match is not None:
        return entry.request.match.model_dump(exclude_defaults=True, mode="json")
    if intake == AGENT_INTAKE:
        # The tag wins: a MSGID names the dataset only on a record with no tag.
        untagged = {"field": AGENT_DATASET_FIELD, "operator": "exists", "negate": True}
        tagged = [
            _one_of(field=field, values=entry.datasets)
            for field in (AGENT_DATASET_FIELD, *AGENT_OTLP_DATASET_FIELDS)
        ]
        by_msgid = _one_of(field=SYSLOG_MSGID_FIELD, values=entry.datasets)
        return {"any": [*tagged, {"all": [by_msgid, untagged]}]}
    shipper = entry.request.match
    if entry.default_intake == "receiver" and shipper is not None and shipper.field:
        # A receiver-only entry names the field its shipper sends, where any other entry's source label.
        if shipper.field != SOURCE_LABEL_FIELD:
            return {"field": shipper.field, "operator": "equals", "value": shipper.value}
    return {"field": SOURCE_LABEL_FIELD, "operator": "equals", "value": source}


def _match_for_all(*, entry: CatalogueEntry, source: str) -> dict[str, Any]:
    """The match that takes the source's records on every intake *entry* lists."""
    tests: list[dict[str, Any]] = []
    for intake in DEFAULT_ORIGIN_ORDER:
        if intake not in entry.intakes:
            continue
        match = _match_for(entry=entry, intake=intake, source=source)
        # An `any` joins this one's list, because a match nests only so deep.
        alternatives = match["any"] if set(match) == {"any"} else [match]
        tests.extend(test for test in alternatives if test not in tests)
    return {"any": tests}


def _parse(*, libyaml: bool, text: str) -> Any:
    """The YAML document *text* holds, through libyaml when PyYAML was built with it."""
    # libyaml, because the catalogue is a thousand-odd files and ruamel's pure-Python parser takes seconds.
    if libyaml:
        return yaml.load(text, Loader=yaml.CSafeLoader)
    return yaml.load(text, Loader=yaml.SafeLoader)


def _shipped_variants(*, capabilities: list[Any], engine: str) -> list[str] | None:
    """The variant names a transform's capability catalogue lists, or None when it lists no such transform."""
    for capability in capabilities:
        if not (isinstance(capability, dict)):
            continue
        if (capability.get("kind"), capability.get("name")) != (TRANSFORM_CAPABILITY_KIND, engine):
            continue
        children = (capability.get("children")) or ([])
        return [str(child.get("name")) for child in children if isinstance(child, dict)]
    return None


def _validation_text(*, exc: ValidationError) -> str:
    """Each failed field of *exc* as ``path: message``, on one line."""
    parts = []
    for error in exc.errors():
        where = ".".join(str(part) for part in error["loc"])
        parts.append(f"{where}: {error['msg']}" if where else error["msg"])
    return ", ".join(parts)


def _catalogue_paths(root: Path) -> list[tuple[str, Path]]:
    """Each catalogue file under *root*, with the holding directory it belongs to.

    A file in *root* itself is ``untagged``. A file in a directory directly under
    *root* takes that directory's name. Nothing deeper is a catalogue file.
    """
    found: list[tuple[str, Path]] = []
    for path in root.glob("*.yaml"):
        if path.is_file() and not path.name.startswith("."):
            found.append((UNTAGGED, path))
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        for path in child.glob("*.yaml"):
            if path.is_file() and not path.name.startswith("."):
                found.append((child.name, path))
    return found


def load_source_catalogue(*, directory: Path | None = None) -> SourceCatalogue:
    """Read every catalogue file, from the installed dfe-schemas package unless *directory* names another.

    A file in a directory directly under the catalogue root is read too, and
    carries that directory as its tag. A file that does not read as a catalogue
    entry is left out with one warning naming it, so one bad file never takes
    the rest with it.
    """
    root = directory if directory is not None else dfe_schemas.schemas_root() / CATALOGUE_DIR
    if not (root.is_dir()):
        raise SourceCatalogueError(
            f"the installed dfe-schemas {dfe_schemas.__version__!r} ships no catalogue at {str(root)!r}"
        )
    entries: dict[str, CatalogueEntry] = {}
    for tag, path in sorted(_catalogue_paths(root), key=lambda item: item[1].stem):
        try:
            entry = _entry_from(path=path, tag=tag)
        except SourceCatalogueError as exc:
            logger.warning("Catalogue file skipped", file=path.name, reason=str(exc))
            continue
        if entry.name in entries:
            logger.warning(
                "Catalogue file skipped",
                file=str(path.relative_to(root)),
                reason=f"an entry named {entry.name!r} is already loaded",
            )
            continue
        entries[entry.name] = entry
    return SourceCatalogue(directory=root, entries=entries)


def catalogue_tags_directory() -> Path:
    """The installed dfe-schemas catalogue, never the seeded schemas volume, whose copy the seed never refreshes."""
    root = dfe_schemas.schemas_root() / CATALOGUE_DIR
    if not root.is_dir():
        raise SourceCatalogueError(
            f"the installed dfe-schemas {dfe_schemas.__version__!r} ships no catalogue at {str(root)!r}"
        )
    return root


def catalogue_tags(*, directory: Path, name: str | None = None) -> list[str]:
    """The holding directories under *directory*, in name order.

    *name* keeps a tag whose name starts with it. The comparison ignores case.
    Catalogue files that sit in *directory* itself, rather than in a holding
    directory, are one tag, ``untagged``.
    """
    prefix = (name or "").casefold()
    names = [
        path.name for path in directory.iterdir() if path.is_dir() and not path.name.startswith(".")
    ]
    loose = [
        path
        for path in directory.glob("*.yaml")
        if path.is_file() and not path.name.startswith(".")
    ]
    if loose and UNTAGGED not in names:
        names.append(UNTAGGED)
    return sorted(tag for tag in names if tag.casefold().startswith(prefix))


def catalogue_tag_dictionary(*, directory: Path) -> dict[str, CatalogueTag]:
    """Pretty names for the holding directories, keyed by directory.

    The file is ``registries/catalogue-tags.yaml`` beside the catalogue. A
    missing or unreadable file leaves the dictionary empty, and a tag it does
    not name keeps the directory key as its name.
    """
    path = directory.parent / "registries" / "catalogue-tags.yaml"
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("Catalogue tag dictionary skipped", file=str(path), reason=str(exc))
        return {}
    if not isinstance(loaded, dict):
        logger.warning(
            "Catalogue tag dictionary skipped",
            file=str(path),
            reason="it is not a mapping",
        )
        return {}
    found: dict[str, CatalogueTag] = {}
    for key, value in loaded.items():
        tag_id = str(key)
        if not isinstance(value, dict):
            continue
        pretty = value.get("name")
        description = value.get("description")
        found[tag_id] = CatalogueTag(
            description=str(description) if description else "",
            id=tag_id,
            name=str(pretty) if pretty else tag_id,
        )
    return found


def catalogue_tag_list(*, directory: Path, name: str | None = None) -> list[CatalogueTag]:
    """The holding directories under *directory*, with the names the console shows.

    *name* keeps a tag whose directory key or display name starts with it. The
    comparison ignores case.
    """
    prefix = (name or "").casefold()
    dictionary = catalogue_tag_dictionary(directory=directory)
    listed = []
    for tag_id in catalogue_tags(directory=directory):
        known = dictionary.get(tag_id)
        tag = known if known is not None else CatalogueTag(description="", id=tag_id, name=tag_id)
        if prefix and not (
            tag.id.casefold().startswith(prefix) or tag.name.casefold().startswith(prefix)
        ):
            continue
        listed.append(tag)
    return listed


def source_catalogue() -> SourceCatalogue:
    """The installed catalogue, read on first use and held, because the wheel does not change under a running process."""
    global _held
    # Concurrent first callers wait for one read rather than each doing it.
    with _HOLD_LOCK:
        if _held is None:
            _held = load_source_catalogue(directory=catalogue_tags_directory())
        return _held


def agent_datasets() -> frozenset[str]:
    """The datasets hyperi-agent sends, each a value a source matches in :data:`SYSLOG_MSGID_FIELD`."""
    return frozenset(
        dataset
        for entry in source_catalogue().entries.values()
        if AGENT_INTAKE in entry.intakes
        for dataset in entry.datasets
    )


def variant_availability(
    *, contract_root: Path | None = None, transform: SourceTransform | None
) -> VariantAvailability:
    """Whether the deployed transform app ships the variant *transform* names, read off its mounted contract."""
    if (transform is None) or (transform.variant is None):
        return VariantAvailability(
            reason="the source selects no compiled variant", state="available"
        )
    service = transform_service(engine=transform.engine)
    capability = f"{TRANSFORM_CAPABILITY_KIND}/{transform.engine}"
    if service not in APP_CATALOGUE:
        return VariantAvailability(
            reason=f"the app manifest declares no {service!r}, so its variants are not known",
            state="unknown",
        )
    try:
        app_contract = contract(root=contract_root, service=service)
    except ContractError:
        return VariantAvailability(
            reason=f"the {service!r} contract is mounted but not readable; "
            f"GET /api/v1/app-contracts/{service} says why",
            state="unknown",
        )
    if not (app_contract.available):
        return VariantAvailability(
            reason=f"no {service!r} contract is mounted, so its variants are not known",
            state="unknown",
        )
    shipped = _shipped_variants(capabilities=app_contract.capabilities, engine=transform.engine)
    if shipped is None:
        return VariantAvailability(
            reason=f"the {service!r} contract lists no {capability!r} capability, so its "
            "variants are not known",
            state="unknown",
        )
    if not (shipped):
        return VariantAvailability(
            reason=f"the {service!r} contract lists no variants under {capability!r}, so they "
            "are not known",
            state="unknown",
        )
    if transform.variant in shipped:
        return VariantAvailability(
            reason=f"the deployed {service!r} ships {transform.variant!r}", state="available"
        )
    return VariantAvailability(
        reason=f"the deployed {service!r} does not ship transform variant {transform.variant!r}",
        state="missing_variant",
    )


def intakes_refused_here(*, entry: CatalogueEntry, settings: Any) -> dict[CatalogueIntake, str]:
    """Each intake of *entry* this deployment cannot run, with the resolver's reason.

    Asks ``resolve_flow`` about the source a create would store, so the picker and the
    save path cannot disagree.
    """
    refused: dict[CatalogueIntake, str] = {}
    for intake in entry.intakes:
        write = write_request_for(entry=entry, intake=intake)
        source = source_from_write(write, source_name=entry.name)
        try:
            resolve_flow(source, settings)
        except FlowError as exc:
            refused[intake] = str(exc)
    return refused


def write_request_for(
    *,
    archive: bool = False,
    entry: CatalogueEntry,
    intake: CatalogueIntake | None = None,
    name: str | None = None,
    transport: SourceTransport | None = None,
    variant: str | None = None,
) -> SourceWriteRequest:
    """Compile *entry* into the write body for *intake*, or for every intake it lists when that is None.

    An entry with a fetcher takes that alone, because a source has a fetcher or a match and
    never both. The caller's name, variant, transport and archive are applied. The source
    records the catalogue entry and its intake where it has just one, and a later edit leaves
    both in place.
    """
    if intake is not None and intake not in entry.intakes:
        raise SourceCatalogueError(
            f"catalogue entry {entry.name!r} does not arrive by {intake!r}; it arrives by "
            f"{', '.join(entry.intakes)}"
        )
    if intake is None and ("fetcher" in entry.intakes or len(entry.intakes) == 1):
        intake = entry.default_intake
    if variant is not None and variant not in entry.variants:
        offered = (", ".join(entry.variants)) or ("none, as it runs no transform")
        raise SourceCatalogueError(
            f"catalogue entry {entry.name!r} has no variant {variant!r}; it has {offered}"
        )
    source = validate_source_name(name=(name) or (entry.name))
    doc = entry.request.model_dump(by_alias=True, exclude_unset=True, mode="json")
    doc["source"] = source
    doc["archive"] = archive
    doc["transport"] = transport
    doc["from_catalogue_item"] = entry.name
    doc["from_catalogue_intake"] = intake
    if intake is None:
        doc["match"] = _match_for_all(entry=entry, source=source)
    elif intake != "fetcher":
        doc.pop("fetcher", None)
        doc["match"] = _match_for(entry=entry, intake=intake, source=source)
    if variant is not None:
        doc["transform"]["variant"] = variant
    return SourceWriteRequest.model_validate(doc)
