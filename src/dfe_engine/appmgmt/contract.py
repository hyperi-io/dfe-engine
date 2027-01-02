#  Project:      dfe-engine
#  File:         appmgmt/contract.py
#  Purpose:      Read an app's own container contract and resolve its config options
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What an app says its own configuration is, read off a mounted directory.

Every DFE Rust app emits its own contract - a JSON Schema of its config and a
catalogue of the capabilities it ships - and a deployment runs the pinned image
once at start to write that pair where the engine reads it. The contract is
therefore written by the exact binary that will read the config, so there is no
copy in this repo to drift against it.

Three answers come out of that pair: the contract as the app wrote it, the
contract flattened to one row per option carrying the value this instance would
run and where that value comes from, and whether a value about to be written is
one the app accepts. A deployment that mounts nothing answers
``available: false`` - the mount is dfe-infra's half of the wiring, and an engine
that has not been given one still serves every other route.
"""

import copy
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from scalo.grippo import MASK_VALUE, mask_url_userinfo
from scalo.logger import logger

from dfe_engine.appmgmt.appconfig import (
    CONFIG_ROOT,
    ENV_ROOT,
    OverlayConflictError,
    custom_env,
    render_custom_env,
)
from dfe_engine.appmgmt.catalogue import APP_CATALOGUE, DEPLOY_SERVICE_PATH
from dfe_engine.gitcrud.engine import del_path, flatten, get_path, set_path
from dfe_engine.manifest import ManifestError, manifest_path
from dfe_engine.masking import (
    CREDENTIAL_MAP,
    CREDENTIAL_REFERENCE_PREFIXES,
    SECRET_GROUPS,
    alert_channels,
    credential_name,
    hides_a_host,
    words,
)

CONTRACT_DIR_ENV = "DFE_ENGINE_APP_CONTRACT_DIR"
"""Where a deployment mounts the directory its apps emitted their contracts into."""

DEFAULT_CONTRACT_DIR = Path("/etc/dfe-engine/content/contract")
"""The conventional mount, so a chart that follows it needs no env var at all."""

SCHEMA_FILE = "config-schema.json"
CAPABILITIES_FILE = "capability-catalog.json"
SOURCE_FILE = "source.json"
"""scalo's own file names - the CLI chooses the directory and nothing else."""

SECRET_MARKERS = ("x-scalo-secret", "x-dfe-secret")  # noqa: S105, RUF100 - schema keywords
"""The schema keywords an app uses to mark a field as credential material.

scalo writes ``x-scalo-secret``. An app built on an older scalo writes ``x-dfe-secret``.
"""

ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*\Z")
"""What a key under ``extraEnv`` may be called.

The whole point of the block is a name no contract declares, so the name is all
there is to check. The value is never judged against the app's schema. ``\\Z``, not ``$``:
``$`` also matches before a trailing newline.
"""

SECTION_TERMS = frozenset(
    {
        "auth",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "cert",
        "certificate",
        "session",
        "cookie",
        "csrf",
        "private",
        "email",
        "phone",
        "onepassword",
    }
)
"""Last words that name a section as often as a value: a mapping named so is read field by field.

``server.auth`` holds the auth mode beside its bearer tokens and dfe-fetcher's
``onepassword`` holds a source's settings, so masking either mapping for its name would
hide settings. A scalar ``REDISCLI_AUTH`` or ``ONEPASSWORD`` is still masked.
"""

SECRET_SOURCE_WORDS = frozenset(
    {"credential", "credentials", "ca", "cert", "key", "config", "existing", "pull"}
)
"""Words that make a name ending in ``secret`` a secret source, not a secret.

It names where a credential is fetched from, which an operator needs to see:
dfe-fetcher's ``credential_secret`` and ``private_key_secret`` and dfe-receiver's
``tls.key_secret`` each hold a ``provider:path:key`` spec such as
``vault:kv/data/github:token``; a chart's ``config_secret``, ``existingSecret`` and
``imagePullSecrets`` name Kubernetes Secrets.
"""

PASTED_CREDENTIAL_ENDINGS = frozenset({("credential", "secret"), ("credentials", "secret")})
"""Secret source endings that take a provider reference, and never a Kubernetes Secret's name."""

_ENV_WORD = "env"
"""The last word of a name for environment variables: one variable's name, or a map of them."""

_SECRET_KEY_NAMES = ("secret", "keys")
_SECRET_REFERENCE = ("existing", "secret")
"""A chart's ``secretKeys`` beside ``existingSecret``: which key of that Secret holds each value.

Every DFE chart sets the pair together, and the map holds key names, not credentials.
"""

REDACTED = MASK_VALUE
"""What stands in for a credential in a document read back over the API.

The mask the shared log scrubber writes, so an operator sees one spelling for a
hidden value wherever it is shown.
"""

IDENTITY_KEYS = ("id", "name")
"""Fields that name a list entry, so a masked entry finds the stored one it was read from.

dfe-fetcher requires an ``id`` on each of its ``connections``. dfe-receiver names
each accepted header by ``name``.
"""

_DOCUMENT_ROOTS = frozenset({"", CONFIG_ROOT, ENV_ROOT})
"""Paths that are a document's own root, where a field beside a credential may still change.

``config`` is the root of the app's config file and ``extraEnv`` of its env file,
so two settings in either are no more tied to each other than two top-level keys.
"""

_MAX_DEPTH = 25
"""Deeper than any shipped contract - the fetcher's, at five, is the deepest."""


class ContractError(ManifestError):
    """Raised when a mounted contract is there but cannot be read."""


class UnjudgedOverlayError(ContractError, OverlayConflictError):
    """Raised when an overlay can't be judged, so a reconcile skips that app alone."""


class MaskedValueError(ValueError):
    """Raised when a write carries the redaction placeholder where nothing is stored."""

    code = "masked_value"
    """The refusal code a route answers with."""


class RefusedConfigError(ValueError):
    """Raised when an app's config holds a value or a key its parser refuses.

    The app stops at startup on it, so the write is refused before it reaches the
    deploy repo.

    Attributes:
        paths: The overlay path of each refusal.
        reasons: One sentence per refusal, in the same order.
    """

    code = "invalid_value"
    """The refusal code a route answers with."""

    def __init__(self, refusals: dict[str, str]) -> None:
        self.paths = list(refusals)
        self.reasons = list(refusals.values())
        super().__init__(", ".join(self.reasons))


class CredentialReentryError(MaskedValueError):
    """Raised when a masked credential is written back beside a field that changed.

    Restoring it would send the stored credential wherever the changed field now
    points, so the caller types the credential again.
    """

    code = "credential_reentry_required"


class ContractSource(StrEnum):
    """Where a contract came from, which is a mount or nowhere."""

    MOUNT = "mount"
    ABSENT = "absent"


class Provenance(StrEnum):
    """What decides an option's value: the operator, the app, the chart, or nothing."""

    OVERLAY = "overlay"
    DEFAULT = "default"
    CHART = "chart"
    UNSET = "unset"


class _Missing:
    """Distinguishes an option with no value from one whose value is ``None``."""


MISSING = _Missing()


@dataclass(frozen=True)
class AppContract:
    """One app's contract, as the pinned image wrote it."""

    service: str
    available: bool
    source: ContractSource
    pinned_ref: str | None = None
    schema_version: str | None = None
    schema: dict[str, Any] = field(default_factory=dict)
    capabilities: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class ConfigField:
    """One config option, and the value this instance would run."""

    path: str
    type: str
    title: str
    description: str
    secret: bool
    enum: list[Any] | None
    suggestions: list[str] | None
    default: Any
    value: Any
    provenance: Provenance
    dial: str | None
    protected: bool
    is_set: bool


@dataclass(frozen=True)
class UnknownEntry:
    """An overlay key under ``config:`` that the contract does not declare."""

    path: str
    value: Any


@dataclass(frozen=True)
class CustomEnvEntry:
    """An environment key the overlay carries beside the declared options."""

    path: str
    value: Any


@dataclass(frozen=True)
class DeclaredOption:
    """One declared option, reduced to what judging a written value needs."""

    path: str
    type: str
    enum: list[Any] | None
    nullable: bool
    accepts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfigView:
    """Every option an instance has, plus the overlay keys none of them explain."""

    available: bool
    fields: list[ConfigField]
    unknown: list[UnknownEntry]
    custom: list[CustomEnvEntry] = field(default_factory=list)


# --- reading the mount ---


def contract_root(path: Path | str | None = None) -> Path | None:
    """Where contracts are read from: the argument, the environment, the mount."""
    return manifest_path(path, CONTRACT_DIR_ENV, DEFAULT_CONTRACT_DIR)


def _read_json(path: Path, *, what: str) -> Any:
    """Read one contract file.

    json rather than the yaml_load the rest of the manifest reading uses: scalo
    writes both spellings and the JSON half is the one to parse, the fetcher's
    schema alone being 167 KB.
    """
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ContractError(f"{what} {path} is not readable: {exc}") from exc


def load_contract(service: str, root: Path | str | None = None) -> AppContract:
    """The contract this deployment mounted for *service*, or that it mounted none.

    A directory with no subdirectory for the app, or a subdirectory with no
    schema, is a deployment whose emit step has not run or does not cover this
    app. That answers ``available: false`` rather than failing: the mount is
    dfe-infra's half of the wiring and every other route still works without it.

    An app the manifest does not declare has no contract, and the directory read is
    the manifest's own name for the app, never the string a caller passed.
    """
    absent = AppContract(service=service, available=False, source=ContractSource.ABSENT)
    base = contract_root(root)
    app = APP_CATALOGUE.get(service)
    if base is None or app is None:
        return absent
    directory = base / app.service
    schema_file = directory / SCHEMA_FILE
    if not schema_file.is_file():
        return absent

    schema = _read_json(schema_file, what="app config schema")
    if not isinstance(schema, dict):
        raise ContractError(f"app config schema {schema_file} is not a mapping")

    capabilities_file = directory / CAPABILITIES_FILE
    capabilities: list[Any] = []
    if capabilities_file.is_file():
        raw = _read_json(capabilities_file, what="app capability catalogue")
        if not isinstance(raw, list):
            raise ContractError(f"app capability catalogue {capabilities_file} is not a list")
        capabilities = raw

    pinned_ref = None
    source_file = directory / SOURCE_FILE
    if source_file.is_file():
        emitted = _read_json(source_file, what="app contract source")
        if isinstance(emitted, dict):
            ref = emitted.get("ref")
            pinned_ref = str(ref) if ref else None

    return AppContract(
        service=service,
        available=True,
        source=ContractSource.MOUNT,
        pinned_ref=pinned_ref,
        # The only version in the contract: the apps all emit JSON Schema 2020-12
        # and nothing in the document names the app's own release.
        schema_version=schema.get("$schema"),
        schema=schema,
        capabilities=capabilities,
    )


type _Stamp = tuple[str, int, int, int] | None


@dataclass(frozen=True, slots=True)
class _Held:
    """A contract and the stamps of the files it was read from."""

    stamps: tuple[_Stamp, ...]
    contract: AppContract


_HELD: dict[str, _Held] = {}

# Apps whose overlays were written with no contract to judge them, warned about once each.
_UNJUDGED: set[str] = set()


def _stamp(path: Path) -> _Stamp:
    """The resolved path, inode, size and mtime of *path*, None when it can't be read."""
    try:
        # A ConfigMap mount swaps a symlink above the file, so only the target's path moves.
        target = path.resolve()
        found = target.stat()
    except OSError:
        return None
    return str(target), found.st_ino, found.st_size, found.st_mtime_ns


def contract(service: str, root: Path | str | None = None) -> AppContract:
    """The mounted contract, held until one of its files changes. An explicit root is never held.

    Raises:
        ContractError: A file of it is there and cannot be read.
    """
    base = contract_root()
    app = APP_CATALOGUE.get(service)
    if root is not None or base is None or app is None:
        return load_contract(service, root)
    # Taken before the read, so a file that changes during it is read again next time.
    stamps = tuple(
        _stamp(base / app.service / name) for name in (SCHEMA_FILE, CAPABILITIES_FILE, SOURCE_FILE)
    )
    held = _HELD.get(service)
    if held is None or held.stamps != stamps:
        held = _Held(stamps=stamps, contract=load_contract(service, base))
        _HELD[service] = held
    return held.contract


# --- the schema, flattened to options ---


def _deref(node: Any, root: dict, seen: tuple[str, ...] = ()) -> dict:
    """Follow ``$ref`` into ``$defs``, keeping the keywords beside the reference.

    A property that references a definition still carries its own description and
    its own whole-object default, and both outrank the target's.
    """
    while isinstance(node, dict) and "$ref" in node:
        ref = str(node["$ref"])
        beside = {k: v for k, v in node.items() if k != "$ref"}
        if not ref.startswith("#/") or ref in seen:
            return beside
        seen = (*seen, ref)
        target: Any = root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            target = target.get(part, {}) if isinstance(target, dict) else {}
        node = {**target, **beside} if isinstance(target, dict) else beside
    return node if isinstance(node, dict) else {}


def _merged(node: dict, root: dict) -> dict:
    """One node with every non-null branch's properties folded in.

    An optional nested block is spelled ``anyOf: [<the block>, null]``, and the
    console has to show what is inside it rather than one box holding an object.
    """
    out = {k: v for k, v in node.items() if k not in ("anyOf", "oneOf", "allOf")}
    props = dict(node.get("properties") or {})
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in node.get(keyword) or ():
            resolved = _deref(branch, root)
            if resolved.get("type") == "null":
                continue
            props.update(resolved.get("properties") or {})
    if props:
        out["properties"] = props
    elif any(k in node for k in ("anyOf", "oneOf", "allOf")):
        # No branch carries properties, so the union is a leaf and the branches
        # are still what says what it accepts.
        return node
    return out


def _type_of(node: dict, root: dict) -> str:
    """The type to render, with the null half of an optional dropped.

    An option taking a mapping or a name reads as the mapping, because the console's
    box for one takes both and its line of text takes the name alone.
    """
    declared = node.get("type")
    if isinstance(declared, str):
        return declared
    if isinstance(declared, list):
        return next((str(t) for t in declared if t != "null"), "null")
    types = _types_of(node, root)
    return "object" if "object" in types else next(iter(types), "")


def _types_of(node: dict, root: dict) -> tuple[str, ...]:
    """Every non-null type a value may take, so a string-or-list option takes either."""
    declared = node.get("type")
    if isinstance(declared, str):
        return () if declared == "null" else (declared,)
    if isinstance(declared, list):
        return tuple(str(t) for t in declared if t != "null")
    out: list[str] = []
    for keyword in ("anyOf", "oneOf"):
        for branch in node.get(keyword) or ():
            for name in _types_of(_deref(branch, root), root):
                if name not in out:
                    out.append(name)
    return tuple(out)


def _enum_of(node: dict, root: dict) -> list[Any] | None:
    """The values this option accepts, in either spelling the apps use.

    ``enum`` is rare in the shipped contracts. A Rust enum comes out as a
    ``oneOf`` of ``const`` branches instead, and that is a dropdown too.
    """
    declared = node.get("enum")
    if isinstance(declared, list) and declared:
        return list(declared)
    for keyword in ("oneOf", "anyOf"):
        branches = node.get(keyword) or ()
        consts = []
        for branch in branches:
            resolved = _deref(branch, root)
            if resolved.get("type") == "null":
                continue
            if "const" not in resolved:
                consts = []
                break
            consts.append(resolved["const"])
        if consts:
            return consts
    return None


def _nullable(node: dict, root: dict) -> bool:
    """Whether the app accepts an explicit null here.

    An optional field is spelled ``anyOf: [<the type>, null]``, so refusing every
    null would refuse clearing a field the app itself declares as clearable.
    """
    declared = node.get("type")
    if isinstance(declared, str):
        return declared == "null"
    if isinstance(declared, list):
        return "null" in declared
    for keyword in ("anyOf", "oneOf"):
        for branch in node.get(keyword) or ():
            if _deref(branch, root).get("type") == "null":
                return True
    return False


def _branches(node: Any, root: dict) -> list[dict]:
    """A node and every non-null branch of it, each resolved.

    An optional value is spelled ``anyOf: [<the value>, null]``, so what it holds -
    its items, its fields, a secret marker - sits on a branch rather than the node.
    """
    resolved = _deref(node, root)
    out = [resolved]
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in resolved.get(keyword) or ():
            out += [found for found in _branches(branch, root) if found.get("type") != "null"]
    return out


def secret_name(name: str, section: str = "", *, mapping: bool = False) -> bool:
    """Whether a name says the value under it is a credential.

    :func:`~dfe_engine.masking.credential_name` decides, with ``section``, the name of
    the mapping holding the value, qualifying a bare ``key`` or ``value``, so
    ``auth_token``, ``bearer-tokens``, ``rootPassword``, ``PGPASSWORD`` and ``tls.key``
    are each one. A name ending in ``secret`` after a word in
    :data:`SECRET_SOURCE_WORDS` is a secret source and is shown.

    ``mapping`` says the value is a mapping or a list of them, which a name whose last
    word is in :data:`SECTION_TERMS` does not hide whole: its fields are judged one by one.
    A mapping whose name ends in ``env`` is judged by the words before it, so
    ``secretEnv``, which maps variable names to their values, is hidden whole while a
    scalar ``password_env`` names a variable and is shown.

    Part of the fleet ships no secret marker at all, so trusting the marker alone
    would hand an operator's Kafka password back over the API. The rule errs towards
    hiding, and holds for an app that has not adopted the marker yet.
    """
    parts = words(name)
    if mapping and len(parts) > 1 and parts[-1] == _ENV_WORD:
        return credential_name("_".join(parts[:-1]), section)
    if not credential_name(name, section):
        return False
    if _names_secret_source(name):
        return False
    return not (mapping and parts[-1] in SECTION_TERMS)


def _names_secret_source(name: str) -> bool:
    """Whether a name ends in ``secret`` after a word in :data:`SECRET_SOURCE_WORDS`."""
    parts = words(name)
    return (
        len(parts) > 1 and parts[-1] in ("secret", "secrets") and parts[-2] in SECRET_SOURCE_WORDS
    )


def _object_branch(branch: dict) -> bool:
    """Whether one resolved schema branch describes a mapping."""
    declared = branch.get("type")
    typed = declared == "object" or (isinstance(declared, list) and "object" in declared)
    return typed or "properties" in branch or isinstance(branch.get("additionalProperties"), dict)


def _takes_fields(node: Any, root: dict) -> bool:
    """Whether a value of this schema is a mapping, or a list of mappings."""
    for branch in _branches(node, root):
        if _object_branch(branch):
            return True
        items = branch.get("items")
        if isinstance(items, dict) and any(_object_branch(b) for b in _branches(items, root)):
            return True
    return False


def _has_fields(value: Any) -> bool:
    """Whether a value is a mapping, or a list holding one."""
    if isinstance(value, dict):
        return True
    return isinstance(value, list) and any(isinstance(item, dict) for item in value)


def _wholly_secret(path: str, node: dict, root: dict) -> bool:
    """Whether an option's whole value is credential material, not just fields inside it.

    Its name says so, its schema marks it, or it lists values each marked secret, as
    bearer tokens are. A map or list of objects with credential fields is not: its
    other fields are settings an operator needs to see. Nor is a secret source, marked
    or not: :func:`_redact` shows the reference it holds.
    """
    parts = path.split(".")
    section = parts[-2] if len(parts) > 1 else ""
    if secret_name(parts[-1], section, mapping=_takes_fields(node, root)):
        return True
    if _names_secret_source(parts[-1]):
        return False
    for branch in _branches(node, root):
        if _marked_secret(branch):
            return True
        items = branch.get("items")
        if isinstance(items, dict) and any(_marked_secret(b) for b in _branches(items, root)):
            return True
    return False


def _marked_secret(branch: dict) -> bool:
    """Whether a schema branch carries either secret marker."""
    return any(branch.get(marker) for marker in SECRET_MARKERS)


def _masked(value: Any) -> Any:
    """The redaction in the shape of what it replaces, so a list stays a list.

    Nothing to hide stays as it is: a null or an empty string says only that no
    credential was written.
    """
    if value is None or value == "":
        return value
    if isinstance(value, list):
        return [_masked(item) for item in value]
    return REDACTED


def _pasted_credential(name: str, value: Any) -> bool:
    """Whether ``value`` stands where a credential's reference belongs and isn't one.

    A list or a mapping isn't judged here, because each part of it is judged itself.
    """
    return (
        words(name)[-2:] in PASTED_CREDENTIAL_ENDINGS
        and not isinstance(value, dict | list)
        and not _holds_reference(name, value)
    )


def _holds_reference(name: str, value: Any) -> bool:
    """Whether ``value``, held under ``name``, says where a secret is kept.

    dfe-fetcher marks ``credential_secret`` as a secret in case an operator pastes the
    credential there, so only text naming a provider is shown.
    """
    return (
        _names_secret_source(name)
        and isinstance(value, str)
        and value.startswith(CREDENTIAL_REFERENCE_PREFIXES)
    )


def _shown_text(text: str) -> str:
    """``text`` with the password of every ``scheme://user:password@`` URL in it masked."""
    return mask_url_userinfo(text, REDACTED)


def _shows_as(text: str, shown: str) -> bool:
    r"""Whether ``text`` is ``shown`` with a new URL password, and points where ``shown`` does.

    A password holding ``/``, ``?``, ``#`` or ``\`` can hide a host a client reads, and
    a mask over it would show only the host after it.
    """
    return _shown_text(text) == shown and not hides_a_host(text)


def _secret_key_names(name: str, value: Any, holder: dict) -> bool:
    """Whether ``value``, held under ``name`` in ``holder``, is a chart's ``secretKeys``."""
    return (
        words(name) == _SECRET_KEY_NAMES
        and isinstance(value, dict)
        and all(isinstance(item, str) for item in value.values())
        and any(words(str(key)) == _SECRET_REFERENCE for key in holder)
    )


def _shown_toggles(value: Any) -> Any:
    """``value`` with every boolean shown and everything else in it masked."""
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return {key: _shown_toggles(item) for key, item in value.items()}
    return _masked(value)


def _redact(
    value: Any, node: Any, root: dict, name: str, section: str = "", *, entry: bool = False
) -> Any:
    """``value`` with every part its schema marks, or its name calls, a secret masked.

    ``node`` is the schema the value was written against, or None where nothing
    declares it, which leaves only the name rule to judge it. ``section`` is the
    name of the mapping holding ``value``, and ``entry`` says ``value`` is an entry
    of a list of that name. Text that survives both carries its URL passwords
    masked, as a connection string does.

    A mapping named per :data:`CREDENTIAL_MAP` has each value masked, and a chart's
    ``secretKeys`` beside ``existingSecret`` is shown: it names keys, not credentials.
    A mapping named per :data:`SECRET_GROUPS` shows its booleans, so the toggle of a
    secret group reads as the toggle it is.
    """
    if isinstance(value, _Missing):
        return value
    if not entry and isinstance(value, dict) and words(name) == SECRET_GROUPS:
        return _shown_toggles(value)
    branches = _branches(node, root) if node is not None else []
    marked = any(_marked_secret(b) for b in branches) and not _holds_reference(name, value)
    hidden = secret_name(name, section, mapping=_has_fields(value))
    if marked or hidden or _pasted_credential(name, value):
        return _masked(value)
    if isinstance(value, str):
        return _shown_text(value)
    if isinstance(value, dict):
        props: dict[str, Any] = {}
        extra: Any = None
        for branch in branches:
            props.update(branch.get("properties") or {})
            if extra is None and isinstance(branch.get("additionalProperties"), dict):
                extra = branch["additionalProperties"]
        by_name = not entry and words(name) == CREDENTIAL_MAP
        out: dict[Any, Any] = {}
        for key, child in value.items():
            if _secret_key_names(str(key), child, value):
                out[key] = {item: _shown_text(text) for item, text in child.items()}
            elif by_name and not _has_fields(child):
                out[key] = _masked(child)
            else:
                out[key] = _redact(child, props.get(key, extra), root, str(key), name)
        return out
    if isinstance(value, list):
        items = next(
            (b["items"] for b in branches if isinstance(b.get("items"), dict)),
            None,
        )
        # An entry is judged under the list's own name, so its fields have a section.
        return [_redact(child, items, root, name, section, entry=True) for child in value]
    return value


def secret_env_name(name: str) -> bool:
    """Whether an environment name says it carries a credential.

    :func:`secret_name` for a scalar: ``DFE_LOADER_KAFKA_SASL_PASSWORD``,
    ``S3_API_KEY``, ``KAFKA_SASL_JAAS_CONFIG``, ``HTTP_AUTHORIZATION`` and
    ``PGPASSWORD`` each say so. A trailing ``KEY`` counts only where a credential word
    qualifies it, so ``S3_SECRET_KEY`` is masked and ``KAFKA_PARTITION_KEY`` is not.
    """
    return secret_name(name)


def _redact_env(env: Any) -> Any:
    """An environment block with every credential it carries masked.

    A value whose name says it is one is masked whole. Any other keeps its text,
    less the password of a URL in it, as ``DATABASE_URL`` would carry.
    """
    if not isinstance(env, dict):
        return env
    return {key: _redact_env_value(str(key), value) for key, value in env.items()}


def _redact_env_value(name: str, value: Any) -> Any:
    """``value`` as :func:`_redact_env` shows it, a list judged entry by entry."""
    if isinstance(value, list):
        return [_redact_env_value(name, item) for item in value]
    if secret_env_name(name) or _pasted_credential(name, value):
        return _masked(value)
    return _shown_text(value) if isinstance(value, str) else value


def redact_overlay(app_contract: AppContract, overlay: dict) -> dict:
    """The overlay with every credential it carries replaced by :data:`REDACTED`.

    The ``config:`` block is read against the app's own schema, so a value the app
    marks secret is hidden whatever it is called. An ``extraEnv`` entry is judged by
    :func:`secret_env_name`. Every other key, and everything when no contract is
    mounted, is judged by name alone.
    """
    schema = app_contract.schema if app_contract.available else {}
    out: dict = {}
    for key, value in overlay.items():
        if key == ENV_ROOT:
            out[key] = _redact_env(value)
        else:
            node = schema if key == CONFIG_ROOT and schema else None
            out[key] = _redact(value, node, schema, str(key))
    return out


def redact_resource(doc: dict) -> dict:
    """Any deploy-repo document with its credentials masked.

    An app overlay names its app at ``deploy.service`` and is read against that
    app's mounted contract. A document naming no app the manifest declares is
    judged by name alone, so a crafted name never picks the file that is read.

    Raises:
        ContractError: The named app's mounted contract is there but unreadable.
    """
    service = _at(doc, DEPLOY_SERVICE_PATH)
    if isinstance(service, str) and service in APP_CATALOGUE:
        found = contract(service)
    else:
        found = AppContract(service="", available=False, source=ContractSource.ABSENT)
    return redact_overlay(found, doc)


def shown_var(doc: dict, path: str, value: Any) -> Any:
    """:func:`redact_var` for text that leaves the engine, where it must never fail.

    An unreadable contract mount leaves the name rule to judge the value, so a
    broken mount cannot block the write that is being described.
    """
    try:
        return redact_var(doc, path, value)
    except ContractError:
        return redact_var({}, path, value)


_PROBE = "probe"
"""A stand-in value, so a path is judged by where it points and not by what it holds."""


def credential_var(doc: dict, path: str, value: Any = MISSING) -> bool:
    """Whether a write of ``value`` at ``path`` in ``doc`` would store a credential.

    True where the path itself is one - its name, the schema's marker, a list of
    marked values - whatever the value, and where ``value`` carries a credential
    field of its own. A boolean is judged as itself, since the stand-in text it would
    otherwise be tried with is masked under a secret group's toggle.
    """
    probes: list[Any] = [_PROBE, [_PROBE]]
    if isinstance(value, bool):
        probes = [value]
    elif not isinstance(value, _Missing):
        probes.append(value)
    return any(shown_var(doc, path, probe) != probe for probe in probes)


def shown_resource(doc: dict) -> dict:
    """:func:`redact_resource` for an error body, where it must never fail.

    An unreadable contract mount leaves the name rule to judge the document.
    """
    try:
        return redact_resource(doc)
    except ContractError:
        return redact_overlay(
            AppContract(service="", available=False, source=ContractSource.ABSENT), doc
        )


def _carries_mask(value: Any) -> bool:
    """Whether :data:`REDACTED` stands anywhere in ``value``, a URL password included."""
    if isinstance(value, str):
        return REDACTED in value
    if isinstance(value, list):
        return any(_carries_mask(item) for item in value)
    if isinstance(value, dict):
        return any(_carries_mask(item) for item in value.values())
    return False


def _named(entries: list, key: str) -> dict[Any, Any] | None:
    """Each entry by its ``key``, or None where one lacks it or two share it."""
    found: dict[Any, Any] = {}
    for entry in entries:
        name = entry.get(key) if isinstance(entry, dict) else None
        if not isinstance(name, str | int) or isinstance(name, bool):
            return None
        if name == REDACTED or name in found:
            return None
        found[name] = entry
    return found


def _same_but_masked(value: Any, stored: Any, shown: Any) -> bool:
    """Whether ``value`` is ``stored`` as a read shows it: equal wherever it is not masked.

    A value the read showed only as a credential may be typed again, and a URL whose
    password alone was masked may take a new password, so neither is compared to what
    is stored: comparing them would answer a guess at the stored credential
    differently from a wrong one, which tells a writer who cannot read it that the
    guess was right. ``shown`` is ``stored`` as the read showed it, or :data:`MISSING`
    where no read showed it.
    """
    if _wholly_masked(shown):
        return True
    if isinstance(shown, str) and REDACTED in shown:
        return isinstance(value, str) and _shows_as(value, shown)
    if isinstance(value, str) and value == REDACTED:
        return stored is not None and not isinstance(stored, _Missing)
    if isinstance(value, str) and REDACTED in value:
        return isinstance(stored, str) and _shown_text(stored) == value
    if isinstance(value, dict):
        return isinstance(stored, dict) and all(
            _same_but_masked(item, stored.get(key, MISSING), _shown_child(shown, key))
            for key, item in value.items()
        )
    if isinstance(value, list):
        if not isinstance(stored, list) or len(value) != len(stored):
            return False
        views = shown if isinstance(shown, list) and len(shown) == len(stored) else None
        return all(
            _same_but_masked(item, stored[i], views[i] if views else MISSING)
            for i, item in enumerate(value)
        )
    return value == stored


def _views(kept: list, shown: Any) -> list[tuple[Any, Any]]:
    """Each stored entry beside the form a read showed it in.

    With no read to go on, the entry itself stands in. A read that showed the list
    as anything but a list of the same length showed no entry at all.
    """
    if isinstance(shown, _Missing):
        return [(entry, entry) for entry in kept]
    if isinstance(shown, list) and len(shown) == len(kept):
        return list(zip(kept, shown, strict=True))
    return [(entry, REDACTED) for entry in kept]


def _restore_list(value: list, stored: Any, shown: Any, path: str) -> list:
    """A written list with each masked entry matched to the stored entry it was read from.

    Entries named by one of :data:`IDENTITY_KEYS` are matched by name, so deleting
    or reordering one cannot hand its credential to a neighbour. Unnamed entries are
    matched in stored order, and only while every stored entry is accounted for and
    each masked one is otherwise unchanged. Anything else cannot be told apart.

    A written entry accounts for a stored one only when it matches the entry as a read
    showed it, so a credential typed back in the clear is counted as new and a guess
    at a stored token is refused whether it is right or wrong.
    """
    kept = stored if isinstance(stored, list) else []
    pairs = _views(kept, shown)
    masked = [item for item in value if _carries_mask(item)]
    for key in IDENTITY_KEYS:
        wanted, by_name = _named(masked, key), _named(kept, key)
        if wanted is not None and by_name is not None:
            seen = {entry[key]: view for entry, view in pairs}
            return [
                restore_masked(
                    item,
                    by_name.get(item[key], MISSING),
                    path=f"{path}[{i}]",
                    shown=seen.get(item[key], MISSING),
                )
                if _carries_mask(item)
                else item
                for i, item in enumerate(value)
            ]
    remaining = list(pairs)
    for item in value:
        if _carries_mask(item):
            continue
        match = next((pair for pair in remaining if pair[1] == item), None)
        if match is not None:
            remaining.remove(match)
    if not remaining:
        return [
            restore_masked(item, MISSING, path=f"{path}[{i}]", shown=MISSING)
            for i, item in enumerate(value)
        ]
    where = path or "the list"
    if len(masked) > len(remaining):
        raise MaskedValueError(
            f"{where} has {len(masked)} masked entries for {len(remaining)} stored, so a "
            "placeholder stands where nothing is stored: write the credential itself"
        )
    if len(masked) < len(remaining):
        raise MaskedValueError(
            f"{where} has {len(masked)} masked entries for {len(remaining)} stored and "
            "nothing names them, so which were removed cannot be told: write the "
            "list's credentials in full"
        )
    behind = iter(remaining)
    out = []
    for i, item in enumerate(value):
        if not _carries_mask(item):
            out.append(item)
            continue
        entry, view = next(behind)
        if not _same_but_masked(item, entry, view):
            raise CredentialReentryError(
                f"{where}[{i}] is masked but no longer matches the stored entry in its "
                "place, and nothing names it: write its credentials in full"
            )
        out.append(restore_masked(item, entry, path=f"{where}[{i}]", shown=view))
    return out


def _shown_child(shown: Any, key: Any) -> Any:
    """What a read showed under ``key`` of a mapping it showed as ``shown``."""
    if isinstance(shown, _Missing):
        return MISSING
    if isinstance(shown, dict):
        return shown.get(key, MISSING)
    return REDACTED


def _holds_mask(value: Any) -> bool:
    """Whether ``value`` is itself a masked credential, or a list of values holding one."""
    if isinstance(value, str):
        return REDACTED in value
    return isinstance(value, list) and any(isinstance(i, str) and REDACTED in i for i in value)


def _holds_mask_near(value: Any) -> bool:
    """Whether ``value`` is a masked credential, or a mapping holding one as a field of its own."""
    if _holds_mask(value):
        return True
    return isinstance(value, dict) and any(_holds_mask(item) for item in value.values())


def _wholly_masked(shown: Any) -> bool:
    """Whether a read showed this value as a credential and nothing else."""
    if isinstance(shown, str):
        return shown == REDACTED
    return isinstance(shown, list) and bool(shown) and all(_wholly_masked(i) for i in shown)


def _number_or_absent(value: Any) -> bool:
    """Whether ``value`` is a number, or nothing at all."""
    if isinstance(value, _Missing):
        return True
    return isinstance(value, int | float) and not isinstance(value, bool)


def _field_unchanged(written: Any, stored: Any, shown: Any, *, numbers_move: bool = False) -> bool:
    """Whether one field beside a masked credential leaves it where it was set.

    A masked value, or a list of them, is judged by its own restore, and a value the
    read showed only as a credential may be typed again. A URL whose password alone
    was masked may take a new password and nothing else. A mapping, or a list as
    long as the stored one, is judged item by item, so a setting inside a neighbour
    that also holds a credential still counts. Anything else is exactly as stored,
    except that ``numbers_move`` lets a number be added, changed or dropped.
    """
    if _holds_mask(written) or _wholly_masked(shown):
        return True
    if isinstance(shown, str) and REDACTED in shown:
        return isinstance(written, str) and _shows_as(written, shown)
    if isinstance(written, dict) and isinstance(stored, dict):
        seen = shown if isinstance(shown, dict) else {}
        return all(
            _field_unchanged(
                written.get(key, MISSING),
                stored.get(key, MISSING),
                seen.get(key, MISSING),
                numbers_move=numbers_move,
            )
            for key in written.keys() | stored.keys()
        )
    if isinstance(written, list) and isinstance(stored, list) and len(written) == len(stored):
        views = shown if isinstance(shown, list) and len(shown) == len(stored) else None
        return all(
            _field_unchanged(
                item, stored[i], views[i] if views else MISSING, numbers_move=numbers_move
            )
            for i, item in enumerate(written)
        )
    if numbers_move and _number_or_absent(written) and _number_or_absent(stored):
        return True
    return written == stored


def _require_unchanged_holder(
    value: dict,
    stored: Any,
    shown: Any,
    path: str,
    *,
    remedy: str = "write the credential itself",
) -> None:
    """Refuse a mapping that holds a masked credential and changed any other field.

    A field holds one when it is a masked credential or a mapping with one as its
    own field, so ``brokers`` beside a ``sasl`` mapping holding a masked password
    counts, and a credential nested deeper does not. A mapping beside the credential
    counts as changed unless only numbers in it changed, because any text in it,
    such as a URL in dfe-fetcher's ``vars`` or inline ``profile``, can name where the
    credential is sent, and ``producer.retries`` beside ``sasl`` cannot. A document
    root never counts, per :data:`_DOCUMENT_ROOTS`. ``remedy`` ends the refusal with
    what the caller can do.

    Raises:
        CredentialReentryError: A field beside a masked credential was changed,
            added or dropped.
    """
    if path in _DOCUMENT_ROOTS:
        return
    kept = stored if isinstance(stored, dict) else {}
    holder = path.rpartition(".")[2]
    masked = {
        key
        for key, item in value.items()
        if _holds_mask_near(item)
        and kept.get(key) is not None
        # An alert channel is a whole address, so no field beside it can point it elsewhere.
        and not alert_channels(str(key), holder)
    }
    if not masked:
        return
    # Only a mapping read back says which fields are credentials. Nothing else does.
    seen = shown if isinstance(shown, dict) else {}
    changed = sorted(
        str(key)
        for key in (value.keys() | kept.keys()) - masked
        if not _field_unchanged(
            value.get(key, MISSING),
            kept.get(key, MISSING),
            seen.get(key, MISSING),
            numbers_move=isinstance(value.get(key), dict) or isinstance(kept.get(key), dict),
        )
    )
    if changed:
        where = path or "the value"
        raise CredentialReentryError(
            f"{where} changed {', '.join(changed)} beside its masked "
            f"{', '.join(sorted(str(key) for key in masked))}, which would send the stored "
            f"credential somewhere it was not set for: {remedy}"
        )


def restore_masked(value: Any, stored: Any = MISSING, *, path: str = "", shown: Any) -> Any:
    """``value`` with every :data:`REDACTED` it carries put back to what is stored there.

    A client that reads a masked document and writes it back hands in the mask
    where the credentials were, and writing that literally would replace each
    credential with the placeholder. A list is matched as :func:`_restore_list`
    says, which refuses rather than guess which stored entry a mask stands for.
    A URL whose password alone was masked restores while the rest of it is unchanged.

    A mapping holding a masked credential restores only while every other field in
    it is as stored: a writer who cannot read a token must not be able to point the
    entry holding it at another host and have the token sent there.

    A value the read showed as one mask comes back as that mask or in full. Masking
    part of it would leave the rest compared to what is stored, which answers a
    right guess at a value the writer never saw differently from a wrong one.

    ``shown`` is ``stored`` as the read showed it, or :data:`MISSING` where no read
    showed it. It is required because without it every stored value is compared in
    the clear.

    Raises:
        MaskedValueError: The placeholder stands where nothing is stored, in a URL
            changed around its masked password, or in a list entry that cannot be
            matched to the stored one it was read from.
        CredentialReentryError: A field beside a masked credential changed, or a
            value read as one mask came back partly masked.
    """
    if isinstance(value, str) and value == REDACTED:
        if isinstance(stored, _Missing) or stored is None:
            raise MaskedValueError(
                f"{path or 'the value'} carries the redaction placeholder {REDACTED!r} "
                "where nothing is stored: write the credential itself"
            )
        return stored
    if isinstance(shown, str) and shown == REDACTED and _carries_mask(value):
        raise CredentialReentryError(
            f"{path or 'the value'} was read as {REDACTED!r} whole, so a write that masks "
            f"only part of it cannot be matched to what is stored: write back {REDACTED!r} "
            "whole, or write it in full"
        )
    if isinstance(value, str) and REDACTED in value:
        if isinstance(stored, str) and _shown_text(stored) == value:
            return stored
        raise MaskedValueError(
            f"{path or 'the value'} carries the redaction placeholder {REDACTED!r} inside "
            "it and is not what is stored there with its password masked: write it in full"
        )
    if isinstance(value, list):
        return _restore_list(value, stored, shown, path) if _carries_mask(value) else value
    if isinstance(value, dict):
        _require_unchanged_holder(value, stored, shown, path)
        kept_map = stored if isinstance(stored, dict) else {}
        return {
            key: restore_masked(
                item,
                kept_map.get(key, MISSING),
                path=f"{path}.{key}" if path else str(key),
                shown=_shown_child(shown, key),
            )
            for key, item in value.items()
        }
    return value


def restore_masked_at(doc: dict, path: str, value: Any) -> Any:
    """:func:`restore_masked` for a write of ``value`` at dot-path ``path`` in ``doc``.

    A write that is not itself a credential is judged again at the mapping it sits
    in, as a write of that whole mapping would be. Without that, a PUT to
    ``kafka.brokers`` moves where ``kafka.sasl.password`` is sent while never
    touching the password. A credential
    typed in beside another sends neither anywhere new.

    Raises:
        MaskedValueError: As :func:`restore_masked` raises it.
        CredentialReentryError: As :func:`restore_masked` raises it, or ``value``
            changes that mapping beside the credential it holds.
    """
    stored = get_path(doc, path, MISSING)
    shown = MISSING if isinstance(stored, _Missing) else shown_var(doc, path, stored)
    restored = restore_masked(value, stored, path=path, shown=shown)
    if not credential_var(doc, path):
        _require_unchanged_enclosing_holder(doc, path, value)
    return restored


def require_clear_keeps_credentials(doc: dict, path: str) -> None:
    """Refuse clearing ``path`` where that changes the mapping it sits in beside a credential.

    A cleared field runs the app's default instead, which moves a stored credential
    beside it as surely as a new value does. Clearing the credential itself, or the
    whole mapping that holds it, sends it nowhere new.

    Raises:
        CredentialReentryError: ``path`` sits beside a credential in a mapping above it.
    """
    if not credential_var(doc, path):
        _require_unchanged_enclosing_holder(doc, path, MISSING)


def _require_unchanged_enclosing_holder(doc: dict, path: str, value: Any) -> None:
    """Refuse a write at ``path`` that changes any mapping above it beside a credential.

    Each mapping above ``path``, below its document root per :data:`_DOCUMENT_ROOTS`,
    is judged as :func:`_require_unchanged_holder` judges a write of it, so
    ``kafka.brokers`` is refused beside ``kafka.sasl.password``, and so is
    ``sources.rest.a.vars.base_url`` beside ``sources.rest.a.auth.token``, while
    ``kafka.producer.retries`` is not. Each mapping is judged as a read showed it with
    ``value`` written in, so every credential in it stands masked beside the change.
    A :data:`MISSING` value is judged as the field removed.

    Raises:
        CredentialReentryError: ``value`` changes a field beside that credential, or
            lands inside a mapping the read showed as one mask.
    """
    parts = path.split(".")
    for depth in range(len(parts) - 1, 0, -1):
        holder = ".".join(parts[:depth])
        if holder in _DOCUMENT_ROOTS:
            return
        stored = get_path(doc, holder, MISSING)
        if not isinstance(stored, dict):
            continue
        shown = shown_var(doc, holder, stored)
        if not _carries_mask(shown):
            continue
        if not isinstance(shown, dict):
            raise CredentialReentryError(
                f"{holder} was read as {REDACTED!r} whole, so {path} inside it cannot be "
                f"written alone: write {holder} in full"
            )
        inner = ".".join(parts[depth:])
        written = copy.deepcopy(shown)
        if isinstance(value, _Missing):
            del_path(written, inner)
        else:
            set_path(written, inner, value)
        _require_unchanged_holder(
            written,
            stored,
            shown,
            holder,
            remedy=f"write {holder} whole, with its credentials typed again",
        )


def redact_var(doc: dict, path: str, value: Any) -> Any:
    """One value about to be written at ``path`` in ``doc``, masked as a read of it would be.

    Judged by :func:`redact_resource` on a document holding only that value and the
    app ``doc`` names, so a write and a read of the same var cannot disagree.

    Raises:
        ContractError: The named app's mounted contract is there but unreadable.
    """
    probe: dict = {}
    service = _at(doc, DEPLOY_SERVICE_PATH)
    if not isinstance(service, _Missing):
        set_path(probe, DEPLOY_SERVICE_PATH, service)
    set_path(probe, path, value)
    return get_path(redact_resource(probe), path)


def walk_schema(schema: dict) -> Iterator[tuple[str, dict, Any]]:
    """Every leaf option in a config schema, as ``(path, node, inherited default)``.

    A node with properties is a section rather than an option, so only the leaves
    are yielded. An array is a leaf whatever its items are: its value is the whole
    list, and no dot path addresses one element of it.
    """

    def descend(node: Any, path: str, inherited: Any, depth: int) -> Iterator[tuple]:
        resolved = _merged(_deref(node, schema), schema)
        props = resolved.get("properties")
        if isinstance(props, dict) and props and depth < _MAX_DEPTH:
            own = resolved.get("default")
            for name, child in props.items():
                if isinstance(own, dict):
                    below = own.get(name, MISSING)
                elif isinstance(inherited, dict):
                    below = inherited.get(name, MISSING)
                else:
                    below = MISSING
                yield from descend(child, f"{path}.{name}" if path else name, below, depth + 1)
            return
        yield path, resolved, inherited

    yield from descend(schema, "", MISSING, 0)


def config_defaults(schema: dict) -> dict[str, Any]:
    """The config an app runs when its file sets nothing, as one document.

    A section's own default is what serde fills an absent section with, so it
    outranks the defaults of the fields inside it. A null default stays null,
    because the app runs that section switched off. A field the schema marks
    secret keeps only an empty default: any other is the redaction literal.
    """

    def build(node: Any, inherited: Any, depth: int) -> Any:
        resolved = _merged(_deref(node, schema), schema)
        own = resolved.get("default", MISSING)
        base = own if isinstance(inherited, _Missing) else inherited
        if any(_marked_secret(branch) for branch in _branches(node, schema)):
            return base if base is None or base == "" else MISSING
        props = resolved.get("properties")
        if not isinstance(props, dict) or not props or depth >= _MAX_DEPTH:
            return base
        if not isinstance(base, (dict, _Missing)):
            return base
        out: dict[str, Any] = {}
        for name, child in props.items():
            below = base.get(name, MISSING) if isinstance(base, dict) else MISSING
            # A section its parent's default leaves out is one the app runs without.
            if (
                isinstance(base, dict)
                and name not in base
                and "default" not in _deref(child, schema)
            ):
                continue
            value = build(child, below, depth + 1)
            if not isinstance(value, _Missing):
                out[name] = value
        if isinstance(base, dict):
            out |= {key: value for key, value in base.items() if key not in props}
        return out if out or isinstance(base, dict) else MISSING

    found = build(schema, MISSING, 0)
    # The schema is held between requests, so a caller merges into its own copy.
    return copy.deepcopy(found) if isinstance(found, dict) else {}


def _catalogue_lists(capabilities: list[Any], key: str) -> dict[str, list[Any]]:
    """Each catalogue field's non-empty ``key`` list, keyed by the dotted config path it names.

    A field's ``schema_path`` names its config leaf, and wins over the path built
    from catalogue names. A ``schema_path`` through an array (``[]``) or a map
    (``{}``) addresses no single option, because an array or map is one leaf here.
    """
    out: dict[str, list[Any]] = {}

    def visit(entries: Any, prefix: str) -> None:
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", ""))
            if not name:
                continue
            path = f"{prefix}.{name}" if prefix else name
            for spec in entry.get("fields") or ():
                if not isinstance(spec, dict):
                    continue
                values = spec.get(key)
                if not (isinstance(values, list) and values and spec.get("name")):
                    continue
                schema_path = spec.get("schema_path")
                if not schema_path:
                    out[f"{path}.{spec['name']}"] = list(values)
                elif "[]" not in schema_path and "{}" not in schema_path:
                    out[str(schema_path)] = list(values)
            visit(entry.get("children"), path)

    visit(capabilities, "")
    return out


def catalogue_enums(capabilities: list[Any]) -> dict[str, list[Any]]:
    """Config paths the capability catalogue constrains, keyed by dotted path.

    The schemas carry almost no constraint - the loader declares
    ``clickhouse.protocol`` as a plain string - while the catalogue names the two
    values it accepts and says which one is refused at startup. The catalogue is
    the better answer, so where it names a field it wins. Paths are keyed as
    :func:`_catalogue_lists` describes.
    """
    return _catalogue_lists(capabilities, "enum_values")


def catalogue_suggestions(capabilities: list[Any]) -> dict[str, list[str]]:
    """Config paths the catalogue offers values for, keyed as :func:`catalogue_enums` keys them.

    ``suggested_values`` fill a form's dropdown for an open option, which still takes any
    value, so nothing here reaches :func:`check_value`. A value that is not a string is
    dropped, since the console renders each one as a choice.
    """
    out: dict[str, list[str]] = {}
    for path, values in _catalogue_lists(capabilities, "suggested_values").items():
        strings = [value for value in values if isinstance(value, str)]
        if strings:
            out[path] = strings
    return out


# --- judging a value before it is committed ---

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def _json_type(value: Any) -> str:
    """The JSON Schema name for a value, so a refusal reads in the schema's words."""
    # bool first, since Python's bool IS an int and would otherwise read "integer".
    if isinstance(value, bool):
        return "boolean"
    for name, types in _JSON_TYPES.items():
        if name != "boolean" and isinstance(value, types):
            return name
    return "null"


def _is_json_type(value: Any, name: str) -> bool:
    """Whether ``value`` is the JSON Schema type ``name``.

    A bool is an int in Python and is not one here: `true` in a chunk-size field
    would otherwise be written as 1.
    """
    if isinstance(value, bool):
        return name == "boolean"
    return isinstance(value, _JSON_TYPES[name])


def declared_options(app_contract: AppContract) -> dict[str, DeclaredOption]:
    """Every option the contract declares, keyed by the overlay path a write uses."""
    enums = catalogue_enums(app_contract.capabilities)
    out: dict[str, DeclaredOption] = {}
    for path, node, _inherited in walk_schema(app_contract.schema):
        if not path:
            continue
        out[f"{CONFIG_ROOT}.{path}"] = DeclaredOption(
            path=f"{CONFIG_ROOT}.{path}",
            type=_type_of(node, app_contract.schema),
            enum=enums.get(path) or _enum_of(node, app_contract.schema),
            nullable=_nullable(node, app_contract.schema),
            accepts=_types_of(node, app_contract.schema),
        )
    return out


def check_value(option: DeclaredOption, value: Any) -> str:
    """Why the app would refuse this value, or empty when it accepts it.

    The apps declare a type everywhere and a closed set almost nowhere, so a value
    that passes here can still be one the app rejects at startup.
    """
    if value is None:
        return "" if option.nullable else f"{option.path} does not accept a null"
    names = [n for n in option.accepts or (option.type,) if n in _JSON_TYPES]
    if names and not any(_is_json_type(value, name) for name in names):
        return f"{option.path} takes {' or '.join(names)}, not {_json_type(value)}"
    if option.enum is not None and value not in option.enum:
        offered = ", ".join(repr(v) for v in option.enum)
        return f"{option.path} takes one of {offered}, not {value!r}"
    return ""


def _schema_child(node: dict | None, key: str, root: dict) -> dict | None:
    """The schema a mapping holds its ``key`` to, or None where the schema does not say."""
    if node is None:
        return None
    found: list[dict] = []
    for branch in _branches(node, root):
        child = (branch.get("properties") or {}).get(key, branch.get("additionalProperties"))
        if isinstance(child, dict):
            found.append(_deref(child, root))
    if len(found) > 1:
        # Each variant of a tagged enum holds the key to its own schema.
        return {"anyOf": found}
    return found[0] if found else None


def _schema_items(node: dict | None, root: dict) -> dict | None:
    """The schema a list holds its entries to, or None where the schema does not say."""
    if node is None:
        return None
    for branch in _branches(node, root):
        items = branch.get("items")
        if isinstance(items, dict):
            return _deref(items, root)
    return None


def reads_key(app_contract: AppContract, path: str) -> bool:
    """Whether the app's schema has a field at ``path``, any name standing for a map's key.

    Args:
        app_contract: The app's mounted contract.
        path: The dot path inside the app's config, such as ``routing.dlq.enabled``.

    Returns:
        False with no contract mounted.
    """
    root = app_contract.schema
    node: dict | None = root
    *parents, field_name = path.split(".")
    for part in parents:
        node = _schema_child(node, part, root)
    if node is None:
        return False
    # An open map admits any name, so only a declared property is a field the app reads.
    return any(field_name in (branch.get("properties") or {}) for branch in _branches(node, root))


# A schema node carrying none of these places no constraint, so it takes a null.
_CONSTRAINING = ("type", "anyOf", "oneOf", "allOf", "properties", "enum", "const")


def _takes_null(node: dict, root: dict) -> bool:
    """Whether a value held to ``node`` may be null."""
    if _nullable(node, root) or None in (node.get("enum") or ()):
        return True
    if "const" in node:
        return node["const"] is None
    unions = [branch for key in ("anyOf", "oneOf") for branch in node.get(key) or ()]
    if any(_takes_null(_deref(branch, root), root) for branch in unions):
        return True
    return not any(key in node for key in _CONSTRAINING)


def _refused_nulls(value: Any, node: dict | None, root: dict, path: str) -> list[str]:
    """Every path in ``value`` holding a null ``node`` declares a field that takes none."""
    if value is None:
        return [path] if node is not None and not _takes_null(node, root) else []
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found += _refused_nulls(
                item, _schema_child(node, str(key), root), root, f"{path}.{key}"
            )
    elif isinstance(value, list):
        items = _schema_items(node, root)
        for index, item in enumerate(value):
            # A null entry in a list of required values is refused like a null field.
            found += _refused_nulls(item, items, root, f"{path}[{index}]")
    return found


def refused_nulls(app_contract: AppContract, path: str, value: Any) -> list[str]:
    """Every place in a write of ``value`` at ``path`` where the app refuses the null it holds.

    The apps refuse a null for any field that is not optional, at any depth, so a
    map value, a struct inside a list or a whole section written with one stops
    the app at startup. A key the schema does not declare is not judged here,
    because the app takes or refuses it whatever it holds. With no contract
    mounted nothing is judged.

    Args:
        app_contract: The app's mounted contract.
        path: The overlay path written, ``config`` or ``config.<option>``.
        value: The value written there.

    Returns:
        The overlay path of each refused null, empty when the app takes the write.
    """
    if not app_contract.available or path.split(".")[0] != CONFIG_ROOT:
        return []
    root = app_contract.schema
    node: dict | None = root
    for part in path.split(".")[1:]:
        node = _schema_child(node, part, root)
    return _refused_nulls(value, node, root, path)


def _denies_unnamed_keys(node: dict | None, root: dict) -> bool:
    """Whether a mapping held to ``node`` stops the app on a key the schema does not name.

    serde's ``deny_unknown_fields`` publishes ``additionalProperties: false``. A key
    named by any variant of an enum is taken, so every object branch has to deny it.
    """
    if node is None:
        return False
    objects = [b for b in _branches(node, root) if "properties" in b or b.get("type") == "object"]
    return bool(objects) and all(b.get("additionalProperties") is False for b in objects)


def _stated_types(node: dict, root: dict) -> set[str]:
    """The JSON types ``node`` and its branches name, empty where none is named."""
    named: set[str] = set()
    for branch in _branches(node, root):
        found = branch.get("type")
        named |= {found} if isinstance(found, str) else set(found or ())
    named.discard("null")
    return named


def _closed_set(value: Any, node: dict, root: dict) -> list[Any]:
    """The values ``node`` offers in place of ``value``, empty where it takes it or offers none."""
    offered: list[Any] = []
    for branch in _branches(node, root):
        if "anyOf" in branch or "oneOf" in branch or "allOf" in branch:
            continue
        named = _stated_types(branch, root)
        if named and not any(_is_json_type(value, name) for name in named):
            continue
        values = [branch["const"]] if "const" in branch else branch.get("enum")
        if not values or value in values:
            return []
        offered += values
    return offered


def _refused_shapes(value: Any, node: dict | None, root: dict, path: str) -> dict[str, str]:
    """Each path in ``value`` holding a type, a value or an unnamed key its schema refuses.

    Reaches inside maps and lists, which the option walk takes as one value each.
    """
    if value is None or node is None:
        return {}
    named = _stated_types(node, root)
    held = _json_type(value)
    if named and held not in named and not (held == "integer" and "number" in named):
        return {path: f"{path} takes {' or '.join(sorted(named))}, not {held}"}
    if offered := _closed_set(value, node, root):
        return {path: f"{path} takes one of {', '.join(map(repr, offered))}, not {value!r}"}
    found: dict[str, str] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            child = _schema_child(node, str(key), root)
            here = f"{path}.{key}"
            if child is None and _denies_unnamed_keys(node, root):
                found[here] = f"{here} is not a key the app reads, and the app stops on it"
            else:
                found |= _refused_shapes(item, child, root, here)
    elif isinstance(value, list):
        items = _schema_items(node, root)
        for index, item in enumerate(value):
            found |= _refused_shapes(item, items, root, f"{path}[{index}]")
    return found


def _judge_options(
    options: dict[str, DeclaredOption], value: Any, path: str
) -> tuple[dict[str, str], list[str]]:
    """Each declared option under ``path`` judged by type and closed set, and each key none explains."""
    option = options.get(path)
    if option is not None:
        reason = "" if value is None else check_value(option, value)
        return ({path: reason} if reason else {}), []
    if not isinstance(value, dict):
        return {}, [path]
    wrong: dict[str, str] = {}
    unexplained: list[str] = []
    for key, child in value.items():
        found, missing = _judge_options(options, child, f"{path}.{key}")
        wrong |= found
        unexplained += missing
    return wrong, unexplained


@dataclass(frozen=True, slots=True)
class ConfigJudgement:
    """What an app makes of a ``config:`` block, by overlay path.

    Attributes:
        refused: Each path the app stops on at startup, with the reason: a null
            the field does not take, a wrong type, a value outside a closed set,
            or a key a section that refuses unnamed keys does not name.
        undeclared: Each path no option declares in a section that takes unnamed
            keys. The app reads past it, so the value has no effect.
    """

    refused: dict[str, str]
    undeclared: list[str]


def judge(app_contract: AppContract, config: dict) -> ConfigJudgement:
    """Judge ``config`` as the app's whole ``config:`` block against its contract.

    With no contract mounted nothing is judged.
    """
    if not app_contract.available:
        return ConfigJudgement(refused={}, undeclared=[])
    root = app_contract.schema
    refused = {
        path: f"{path} does not accept a null"
        for path in refused_nulls(app_contract, CONFIG_ROOT, config)
    }
    wrong, unexplained = _judge_options(declared_options(app_contract), config, CONFIG_ROOT)
    refused |= {path: reason for path, reason in wrong.items() if path not in refused}
    for path, reason in _refused_shapes(config, root, root, CONFIG_ROOT).items():
        if not _under_any(path, refused):
            refused[path] = reason
    undeclared = [p for p in unexplained if not _under_any(p, refused)]
    return ConfigJudgement(refused=refused, undeclared=undeclared)


def _under_any(path: str, refused: dict[str, str]) -> bool:
    """Whether ``path`` is a refused path or sits inside one."""
    return any(path == r or path.startswith((f"{r}.", f"{r}[")) for r in refused)


def check_overlay(doc: dict) -> None:
    """Refuse an instance overlay whose ``config:`` block its app would stop on.

    The app's chart renders that block as the app's file verbatim, so the
    refusal has to happen before the overlay is written. Every writer meets it,
    the source compilers included. An overlay naming no app in the manifest is
    not an app's config and passes.

    With no contract mounted for the app the overlay passes, and the first such
    write warns, because nothing then stops a refused value reaching the pod.

    Raises:
        RefusedConfigError: The block holds what :func:`judge` refuses.
        UnjudgedOverlayError: The app's contract is there and cannot be read.
    """
    service = str(get_path(doc, DEPLOY_SERVICE_PATH, default="") or "")
    config = doc.get(CONFIG_ROOT)
    # A null or absent block renders as an empty config, which the app reads as defaults.
    if service not in APP_CATALOGUE or not isinstance(config, dict):
        return
    try:
        found = contract(service)
    except ContractError as exc:
        logger.warning("config contract not readable", app=service, error=str(exc))
        raise UnjudgedOverlayError(
            f"{service}'s config contract can't be read, so its overlay was not written"
        ) from exc
    if not found.available:
        if service not in _UNJUDGED:
            _UNJUDGED.add(service)
            logger.warning(
                "no config contract is mounted for this app, so its overlay writes are "
                "not checked for a value the app refuses at startup",
                app=service,
                contract_dir=str(contract_root() or ""),
            )
        return
    refused = judge(found, config).refused
    if refused:
        raise RefusedConfigError(refused)


_DERIVED_BINDINGS = (
    "the engine derives the ingest bindings from the ingest credentials, so change those instead"
)


def env_setting(service: str, name: str) -> str:
    """The dot path *service* reads environment *name* as, empty where the name is not its own."""
    # An app takes any case, and either one underscore or two after its own name.
    prefix = f"{service.replace('-', '_')}_".lower()
    read = name.strip().lower()
    if not read.startswith(prefix):
        return ""
    return read.removeprefix(prefix).lstrip("_").replace("__", ".")


# What Compose trims from around a value.
_COMPOSE_BLANKS = " \t\v\f\r\x85\xa0"


def _env_lines(text: str) -> list[str]:
    """*text* as Docker Compose splits an env file, which is at a newline and nothing else."""
    return text.split("\n")


def compose_env(env: dict[str, Any]) -> dict[str, str]:
    """What a container gets from the env file the engine renders for *env*."""
    texts: dict[str, str] = {}
    # By line, because a value or a key can carry a second assignment.
    for line in _env_lines(render_custom_env(env)):
        if not line:
            continue
        name, _, value = line.partition("=")
        value = value.strip(_COMPOSE_BLANKS)
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        texts[re.sub(r"^export\s+", "", name.strip())] = value
    return texts


def binding_overrides(doc: dict, service: str) -> dict[str, Any]:
    """Each key of *doc*, *service*'s overlay, that would cover its compiled ingest bindings."""
    app = APP_CATALOGUE.get(service)
    path = app.routing_paths.get("ingest_bindings") if app is not None else None
    if path is None:
        return {}
    inner = path.removeprefix(f"{CONFIG_ROOT}.")
    found: dict[str, Any] = {}
    # The chart merges configOverrides over config, and an app reads its environment over both.
    value = _at(doc, f"configOverrides.{inner}")
    if not isinstance(value, _Missing):
        found[f"configOverrides.{inner}"] = value
    for key, item in custom_env(doc).items():
        settings = [env_setting(service, name) for name in compose_env({key: item})]
        if any(setting == inner or setting.startswith(f"{inner}.") for setting in settings):
            found[f"{ENV_ROOT}.{key}"] = item
    return found


def check_binding_overrides(doc: dict, stored: dict, service: str) -> None:
    """Refuse a write that adds or changes an override of the derived bindings.

    Raises:
        RefusedConfigError: *doc* holds an override that *stored* does not.
    """
    standing = binding_overrides(stored, service)
    added = [
        key
        for key, value in binding_overrides(doc, service).items()
        if key not in standing or standing[key] != value
    ]
    if added:
        raise RefusedConfigError(dict.fromkeys(added, _DERIVED_BINDINGS))


def check_env_value(value: Any) -> str:
    """Why this value cannot become an environment entry, or empty when it can."""
    if isinstance(value, (dict, list)):
        return "an environment value is one scalar, not a list or a mapping"
    if isinstance(value, str) and ("\r" in value or len(_env_lines(value)) > 1):
        return "an environment value carries no line break: a second line is a second key"
    return ""


def _chart_derived(service: str, overlay: dict, *, chart_deployed: bool = True) -> dict[str, str]:
    """The options the deployment decides for an instance with this overlay, and what decides each.

    Keyed by the path inside the config file. The app's ``deployment_owned`` in the
    manifest, less every gated path whose overlay value is empty, because the
    deployment renders nothing for it then. A path the app's schema does not carry
    never matches a field.

    ``chart_deployed`` is false on a target with no chart, where the deployment's
    base config sits under the overlay and so decides nothing.
    """
    app = APP_CATALOGUE.get(service)
    if app is None or not chart_deployed:
        return {}
    prefix = f"{CONFIG_ROOT}."
    return {
        path.removeprefix(prefix): supplier
        for path, supplier in app.deployment_owned.items()
        if path not in app.deployment_owned_when
        or _chart_value_set(overlay, app.deployment_owned_when[path])
    }


def _chart_value_set(overlay: dict, path: str) -> bool:
    """Whether a chart value is set as a Helm ``with`` reads it: present and not empty."""
    value = _at(overlay, path)
    return not isinstance(value, _Missing) and bool(value)


def chart_supplier(
    service: str, path: str, overlay: dict, *, chart_deployed: bool = True
) -> str | None:
    """What the deployment sets this option with, or None where it sets nothing.

    ``path`` is the overlay path, ``config.`` rooted, so a caller compares the
    request's own keys rather than re-deriving them. ``overlay`` is the
    instance's, which decides the options the chart sets only on a value of its own,
    so a caller with no overlay passes ``{}`` and says it has none.
    ``chart_deployed`` is as for :func:`_chart_derived`.
    """
    inner = path.split(".", 1)[1] if path.startswith(f"{CONFIG_ROOT}.") else path
    return _chart_derived(service, overlay, chart_deployed=chart_deployed).get(inner)


def chart_env_names(service: str, overlay: dict, *, chart_deployed: bool = True) -> dict[str, str]:
    """Environment names the deployment sets for this app, each with the option it decides.

    A supplier in the app's ``deployment_owned`` is either an environment name or a
    values path, and only the names are keys here: ``ENV_NAME`` tells the two apart,
    so what an ``extraEnv`` key is compared against is data rather than prose.
    Where one variable decides several options the first is reported, which is
    enough to say what the operator would be shadowing. ``overlay`` and
    ``chart_deployed`` are as for :func:`chart_supplier`.
    """
    out: dict[str, str] = {}
    derived = _chart_derived(service, overlay, chart_deployed=chart_deployed)
    for inner, supplier in derived.items():
        if ENV_NAME.match(supplier):
            out.setdefault(supplier, f"{CONFIG_ROOT}.{inner}")
    return out


# --- resolving one instance's values ---


def _at(doc: Any, path: str) -> Any:
    """The overlay's value at a dotted path, or MISSING when it carries none."""
    node = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return MISSING
        node = node[part]
    return node


def _declares(path: str, leaves: set[str]) -> bool:
    """Whether some option in the contract explains this flattened overlay key."""
    parts = path.split(".")
    for depth in range(1, len(parts) + 1):
        prefix = ".".join(parts[:depth])
        if prefix in leaves or prefix.split("[", 1)[0] in leaves:
            return True
    return False


def resolve_config(
    app_contract: AppContract,
    overlay: dict,
    *,
    is_protected: Callable[[str], bool] | None = None,
    chart_deployed: bool = True,
) -> ConfigView:
    """Every option this instance has, with its value and where the value comes from.

    Paths are the overlay's own - ``config.<schema path>`` - so what this reports
    is what a write addresses.

    A chart-derived path is reported as such before the overlay is consulted: the
    deployment decides it, and telling the console an overlay key governs a broker
    list a transform's env contract overrides is the answer this provenance
    exists to prevent. ``chart_deployed`` is as for :func:`chart_supplier`.
    """
    block = overlay.get(CONFIG_ROOT)
    block = block if isinstance(block, dict) else {}
    derived = _chart_derived(app_contract.service, overlay, chart_deployed=chart_deployed)
    enums = catalogue_enums(app_contract.capabilities)
    suggestions = catalogue_suggestions(app_contract.capabilities)
    protected = is_protected or (lambda _path: False)

    fields: list[ConfigField] = []
    leaves: set[str] = set()
    for path, node, inherited in walk_schema(app_contract.schema):
        if not path:
            continue
        leaves.add(path)
        full = f"{CONFIG_ROOT}.{path}"
        written = _at(block, path)
        default = node.get("default", MISSING) if isinstance(inherited, _Missing) else inherited
        has_default = not isinstance(default, _Missing)
        secret = _wholly_secret(path, node, app_contract.schema)

        if path in derived:
            provenance = Provenance.CHART
        elif not isinstance(written, _Missing):
            provenance = Provenance.OVERLAY
        elif has_default:
            provenance = Provenance.DEFAULT
        else:
            provenance = Provenance.UNSET

        value = written if not isinstance(written, _Missing) else default
        # An option holding credential fields shows with only those fields masked.
        if not secret:
            parts = path.split(".")
            section = parts[-2] if len(parts) > 1 else ""
            default = _redact(default, node, app_contract.schema, parts[-1], section)
            value = _redact(value, node, app_contract.schema, parts[-1], section)
        fields.append(
            ConfigField(
                path=full,
                type=_type_of(node, app_contract.schema),
                title=str(node.get("title", "")),
                description=str(node.get("description", "")),
                secret=secret,
                enum=enums.get(path) or _enum_of(node, app_contract.schema),
                suggestions=suggestions.get(path),
                # A marked secret's schema default is the literal ***REDACTED***,
                # which rendered as a placeholder tells an operator to type around it.
                default=None if secret else (default if has_default else None),
                value=None if secret else (value if not isinstance(value, _Missing) else None),
                provenance=provenance,
                dial=None,
                protected=protected(full),
                # Written here, or supplied by the chart: either way the instance
                # runs a value, which is all a secret is allowed to report.
                is_set=not isinstance(written, _Missing) or provenance is Provenance.CHART,
            )
        )

    # Read back through the same redaction as the values route: an undeclared key
    # named like a credential is still one.
    shown = _redact(block, app_contract.schema or None, app_contract.schema, CONFIG_ROOT)
    unknown = [
        UnknownEntry(path=f"{CONFIG_ROOT}.{path}", value=value)
        for path, value in flatten(shown).items()
        if not _declares(path, leaves)
    ]
    # Apart from `unknown`, which is an overlay key that has outrun its contract.
    # An extraEnv key is outside every contract on purpose.
    custom = [
        CustomEnvEntry(path=f"{ENV_ROOT}.{key}", value=value)
        for key, value in sorted(_redact_env(custom_env(overlay)).items())
    ]
    return ConfigView(
        available=app_contract.available, fields=fields, unknown=unknown, custom=custom
    )
