#  Project:      dfe-engine
#  File:         appmgmt/relay_delivery.py
#  Purpose:      Refuse app settings that could lose a remote site's confirmed records
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the pipeline's apps need set while a ``relay`` credential exists.

A remote site deletes a record once the receiver confirms it, so the receiver refuses to
start on settings that could lose one. The engine refuses the overlay write first, by the
same rules, and holds the loader's dead letter queue on as well. It also holds the loader
and each transform to acknowledging its input only once the record is passed on.

A write is refused only for a fault it adds, so a write that leaves an old one standing
still lands, and so does one that mends it. The write that puts the first remote site in the
receiver's config is held to every deployed app, as a new credential is. One that takes a site
out while the engine holds its credential is refused.
"""

import copy
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from scalo.logger import logger

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.engine import ResourceNotFoundError, get_path, set_path
from dfe_engine.orgs.ingest_credentials import unread_files
from dfe_engine.orgs.tenancy import RECEIVER, Tenancy
from dfe_engine.yaml_utils import (
    STORED_YAML_ERRORS,
    deep_merge,
    yaml_load_string_scoped,
)

from . import appconfig, contract, instances
from .catalogue import (
    APP_CATALOGUE,
    DEPLOY_SERVICE_PATH,
    TRANSFORM_SERVICE_PREFIX,
    Multiplicity,
    services,
)
from .scaling import DeployTarget

LOADER = "dfe-loader"
TRANSFORMS = tuple(name for name in services() if name.startswith(TRANSFORM_SERVICE_PREFIX))

_DLQ = "routing.dlq"
_ACKNOWLEDGEMENTS = ("server.acknowledgements.enabled", "otlp.acknowledgements.enabled")
_OVERRIDES = "kafka.librdkafka_overrides"
_BROKERS = "kafka.brokers"
_BINDINGS = "ingest_bindings.credentials"
_TRANSPORT = "transport"
_INPUT_ACKNOWLEDGEMENTS = {
    "kafka": "kafka.acknowledgements.enabled",
    "grpc": "grpc.acknowledgements.enabled",
}
"""The loader's acknowledgement setting for each input it can read."""
_SOURCE_ACKNOWLEDGEMENTS = "source.acknowledgements.enabled"

_ACKS = ("acks", "request.required.acks")
"""The producer settings that say how many replicas have to hold a record."""

_MAX_RECORD = 900 * 1024
"""dfe-receiver's ``MAX_RECORD``, the most bytes in one relayed record."""

_LEAST_FILE_BYTES = _MAX_RECORD // 3 * 4 + 4096
"""The smallest dead letter file that holds a whole record as base64 beside its entry's fields."""

_DLQ_DEFAULTS = {"enabled": True, "mode": "cascade", "file_enabled": True, "kafka_enabled": True}

_DEFAULTS: dict[str, dict[str, Any]] = {
    RECEIVER: {
        "routing": {"dlq": {**_DLQ_DEFAULTS, "file_max_bytes": 32 << 20}},
        "server": {"acknowledgements": {"enabled": True}},
        "otlp": {"acknowledgements": {"enabled": True}},
        "kafka": {},
        "wec": {"enabled": False},
    },
    LOADER: {
        "routing": {"dlq": dict(_DLQ_DEFAULTS)},
        "transport": "kafka",
        "kafka": {"acknowledgements": {"enabled": True}},
        "grpc": {"acknowledgements": {"enabled": True}},
    },
    **{name: {"source": {"acknowledgements": {"enabled": True}}} for name in TRANSFORMS},
}
"""Each app's own defaults, for a key its mounted contract does not state."""

_JUDGED: dict[str, tuple[str, ...]] = {
    RECEIVER: (
        *_ACKNOWLEDGEMENTS,
        _BROKERS,
        f"{_OVERRIDES}.acks",
        *(f"{_DLQ}.{key}" for key in (*_DLQ_DEFAULTS, "file_max_bytes", "file_durable")),
        "wec.enabled",
    ),
    LOADER: (
        _BROKERS,
        _TRANSPORT,
        *_INPUT_ACKNOWLEDGEMENTS.values(),
        *(f"{_DLQ}.{key}" for key in _DLQ_DEFAULTS),
    ),
    **dict.fromkeys(TRANSFORMS, (_SOURCE_ACKNOWLEDGEMENTS,)),
}
"""Every setting an environment name is read for."""


class RelayDeliveryError(appconfig.OverlayConflictError):
    """Raised when a setting could lose a record a remote site was told is safe.

    Attributes:
        settings: The settings at fault, empty where a file could not be judged.
    """

    code = "relay_delivery_unsafe"

    def __init__(self, reason: str, settings: Iterable[str] = ()) -> None:
        super().__init__(reason)
        self.settings = tuple(dict.fromkeys(settings))


def _flag(text: str) -> bool | None:
    """A flat name's text as the apps read a bool, None where they ignore it."""
    return {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}.get(
        text.lower()
    )


def _listed(text: str) -> list[str]:
    return [item.strip() for item in text.split(",") if item.strip()]


_FLAT: dict[str, tuple[str, Callable[[str], Any]]] = {
    "DLQ_ENABLED": (f"{_DLQ}.enabled", _flag),
    "DLQ_MODE": (f"{_DLQ}.mode", str),
    "KAFKA_BROKERS": (_BROKERS, _listed),
}
"""The flat names both apps read after the nested ones, each with its setting and parser."""


def _nested_value(text: str) -> Any:
    """A nested name's text as the apps parse one."""
    text = text.strip()
    if text in {"true", "false"}:
        return text == "true"
    # A 64-bit integer has at most 20 digits, and int() raises on thousands.
    if re.fullmatch(r"[+-]?\d{1,20}", text):
        return int(text)
    if text.startswith("[") and text.endswith("]"):
        return _listed(text[1:-1])
    if len(text) > 1 and text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    return text


def _env_text(value: Any) -> str:
    """An ``extraEnv`` value as the container's environment holds it."""
    if value is None:
        return ""
    return str(value).lower() if isinstance(value, bool) else str(value)


def _apply_env(
    service: str, config: dict[str, Any], env: dict[str, str], *, env_file: bool = False
) -> tuple[dict[str, str], dict[str, str]]:
    """Set in *config* what *env* sets, as *service* reads it.

    Returns:
        The name that set each setting, and why each name that cannot be judged is refused.
    """
    prefix = f"{service.upper().replace('-', '_')}_"
    judged = _JUDGED[service]
    settings = {name: contract.env_setting(service, name) for name in env}
    texts = {name: text for name, text in env.items() if settings[name] and text}
    set_by: dict[str, str] = {}
    refused: dict[str, str] = {}
    for name, text in texts.items():
        setting = settings[name]
        if any(path.startswith(f"{setting}.") for path in judged):
            refused[f"extraEnv.{name}"] = (
                f"extraEnv.{name} holds the whole {setting} section, which the engine cannot "
                "check, so set each key by a name of its own"
            )
        elif setting in judged:
            if setting in set_by and texts[set_by[setting]].strip() != text.strip():
                refused[f"extraEnv.{name}"] = (
                    f"extraEnv.{name} and extraEnv.{set_by[setting]} set {setting} differently"
                )
            set_path(config, setting, _nested_value(text))
            set_by[setting] = name
    unread: list[str] = []
    for suffix, (setting, read) in _FLAT.items():
        text = texts.get(f"{prefix}{suffix}")
        if not text or setting not in judged:
            continue
        # Compose may rewrite the text into one the app does read.
        if (value := read(text)) is None:
            unread.append(f"{prefix}{suffix}")
        else:
            set_path(config, setting, value)
            set_by[setting] = f"{prefix}{suffix}"
    for name in [*set_by.values(), *unread] if env_file else ():
        if "$" in texts[name] or "#" in texts[name]:
            refused[f"extraEnv.{name}"] = (
                f"extraEnv.{name} holds a $ or a #, which Compose may not pass on as written"
            )
    return set_by, refused


def _receiver_needs(config: dict[str, Any], bus: bool) -> dict[str, str]:
    """What each wrong receiver setting has to be, in the order the receiver checks them."""
    needs = {
        setting: "has to be true"
        for setting in _ACKNOWLEDGEMENTS
        if get_path(config, setting) is not True
    }
    has_kafka = bus or bool(get_path(config, _BROKERS))
    overrides = get_path(config, _OVERRIDES)
    if has_kafka and isinstance(overrides, dict):
        for key, value in overrides.items():
            if str(key).strip() in _ACKS and str(value).strip() not in {"all", "-1"}:
                needs[f"{_OVERRIDES}.{key}"] = "has to be all"
    dlq = _queue(config)
    # Kafka's copy of a dead letter is cut short of a whole record, so a file always has to hold it.
    if dlq.get("enabled") is not True:
        needs[f"{_DLQ}.enabled"] = "has to be true"
    if dlq.get("mode") == "kafka_only":
        needs[f"{_DLQ}.mode"] = "has to be one that writes a file, so not kafka_only"
    if dlq.get("file_enabled") is not True:
        needs[f"{_DLQ}.file_enabled"] = "has to be true"
    durable = dlq.get("file_durable")
    if (get_path(config, "wec.enabled") if durable is None else durable) is not True:
        needs[f"{_DLQ}.file_durable"] = "has to be true"
    most = dlq.get("file_max_bytes")
    to_kafka = (
        has_kafka and dlq.get("kafka_enabled") is not False and dlq.get("mode") != "file_only"
    )
    # At 0 a file keeps a record whole, and Kafka beside it does not.
    unlimited = most == 0 and not to_kafka
    if type(most) is not int or (most < _LEAST_FILE_BYTES and not unlimited):
        needs[f"{_DLQ}.file_max_bytes"] = (
            f"has to be at least {_LEAST_FILE_BYTES}, to hold a record of {_MAX_RECORD} bytes"
        )
    return needs


def _loader_needs(config: dict[str, Any], bus: bool) -> dict[str, str]:
    """What each wrong loader setting has to be, so a record it cannot insert is kept."""
    needs: dict[str, str] = {}
    transport = "grpc" if get_path(config, _TRANSPORT) == "grpc" else "kafka"
    if get_path(config, _INPUT_ACKNOWLEDGEMENTS[transport]) is not True:
        needs[_INPUT_ACKNOWLEDGEMENTS[transport]] = "has to be true"
    dlq = _queue(config)
    mode = dlq.get("mode")
    if dlq.get("enabled") is not True:
        needs[f"{_DLQ}.enabled"] = "has to be true"
    if mode == "disabled":
        needs[f"{_DLQ}.mode"] = "has to be one that keeps dead letters, so not disabled"
    to_file = dlq.get("file_enabled") is True and mode != "kafka_only"
    has_kafka = bus or bool(get_path(config, _BROKERS))
    to_kafka = dlq.get("kafka_enabled") is True and mode != "file_only" and has_kafka
    if not (to_file or to_kafka):
        needs[_DLQ] = "has to have a file or a Kafka topic that takes dead letters"
    return needs


def _transform_needs(config: dict[str, Any], bus: bool) -> dict[str, str]:
    """What a wrong transform setting has to be, so its source waits for the sink."""
    if get_path(config, _SOURCE_ACKNOWLEDGEMENTS) is True:
        return {}
    return {_SOURCE_ACKNOWLEDGEMENTS: "has to be true"}


_NEEDS: dict[str, Callable[[dict[str, Any], bool], dict[str, str]]] = {
    RECEIVER: _receiver_needs,
    LOADER: _loader_needs,
    **dict.fromkeys(TRANSFORMS, _transform_needs),
}


def _queue(config: dict[str, Any]) -> dict[str, Any]:
    dlq = get_path(config, _DLQ)
    return dlq if isinstance(dlq, dict) else {}


def _defaults(service: str) -> dict[str, Any]:
    """The part of *service*'s own defaults that is judged, its mounted contract's first."""
    defaults = copy.deepcopy(_DEFAULTS[service])
    try:
        stated = contract.config_defaults(contract.contract(service).schema)
    except contract.ContractError:
        return defaults
    judged = {key: stated[key] for key in defaults if key in stated}
    if service == LOADER and isinstance(judged.get("kafka"), dict):
        # The loader's default broker is a placeholder, so no dead letter can count on it.
        judged["kafka"] = {k: v for k, v in judged["kafka"].items() if k == "acknowledgements"}
    return deep_merge(defaults, appconfig.without_nulls(judged))


def _on_compose(settings: Any) -> bool:
    return DeployTarget(settings.deployment.target) is DeployTarget.DOCKER


def _stated(doc: dict, settings: Any, base: dict[str, Any]) -> dict[str, Any]:
    """What the deployment and *doc* set in the app's config, before its environment."""
    layers = [base, doc.get(appconfig.CONFIG_ROOT)]
    # The chart alone merges configOverrides.
    if not _on_compose(settings):
        layers.append(doc.get("configOverrides"))
    config: dict[str, Any] = {}
    for layer in layers:
        if isinstance(layer, dict):
            deep_merge(config, copy.deepcopy(layer))
    return appconfig.without_nulls(config)


def _relay_bindings(config: dict[str, Any]) -> set[str]:
    """The credential of each remote site the receiver's bindings in *config* hold."""
    credentials = get_path(config, _BINDINGS)
    if not isinstance(credentials, dict):
        return set()
    return {
        str(name)
        for name, binding in credentials.items()
        if isinstance(binding, dict) and binding.get("relay") is not None
    }


def _bound_sites(doc: dict | None, settings: Any, base: dict[str, Any] | None) -> set[str]:
    """The credential of each remote site a receiver running *doc* over *base* holds."""
    return set() if doc is None else _relay_bindings(_stated(doc, settings, base or {}))


def _env_texts(doc: dict, settings: Any) -> dict[str, str]:
    """What the container running *doc* gets from its ``extraEnv``."""
    env = appconfig.custom_env(doc)
    if not _on_compose(settings):
        return {str(name): _env_text(value) for name, value in sorted(env.items())}
    return contract.compose_env(env) if appconfig.custom_env_dir(settings) is not None else {}


def _faults(
    service: str, doc: dict, settings: Any, base: dict[str, Any] | None, *, bound: bool = False
) -> dict[str, str]:
    """Why *service* running *doc* could lose a remote site's record, by setting.

    *base* is the deployment's own config, None where it cannot be read. *bound* says
    the config this one replaces already holds a remote site.
    """
    stated = _stated(doc, settings, base or {})
    # Over a base that cannot be read, only the config replaced says a sync has been.
    awaits_sync = not bound if base is None else not _relay_bindings(stated)
    if service == RECEIVER and awaits_sync:
        # A sync writes each beside the first binding, bar one the base config sets.
        for setting in (*_ACKNOWLEDGEMENTS, f"{_DLQ}.file_durable"):
            if get_path(stated, setting) is None:
                set_path(stated, setting, True)
    config = deep_merge(_defaults(service), stated)
    # A direct deployment's loader takes gRPC unless its own config says otherwise.
    if service == LOADER and settings.transport.default == "direct":
        if get_path(stated, _TRANSPORT) is None:
            set_path(config, _TRANSPORT, "grpc")
    set_by, faults = _apply_env(
        service, config, _env_texts(doc, settings), env_file=_on_compose(settings)
    )
    for setting, need in _NEEDS[service](config, settings.transport.bus_present).items():
        name = set_by.get(setting)
        faults[setting] = (
            f"extraEnv.{name} sets {setting}, which {need}" if name else (f"{setting} {need}")
        )
    return faults


def _service(name: str, doc: dict, settings: Any) -> str:
    """The app an overlay deploys: the one it names, else its file name's.

    Compose goes by the file name alone.
    """
    named = get_path(doc, DEPLOY_SERVICE_PATH)
    by_name = settings is not None and _on_compose(settings)
    if isinstance(named, str) and named and not by_name:
        return named
    app = instances.parse_overlay_name(name)
    return app.service if app is not None else ""


def _is_delivered(settings: Any) -> bool:
    """Whether anything here takes an overlay to its app."""
    return not _on_compose(settings) or appconfig.enabled(settings)


def _base(service: str, settings: Any) -> dict[str, Any] | None:
    """The deployment's own config for *service*, None where it cannot be read."""
    if not _on_compose(settings):
        return {}
    try:
        return appconfig.base_config(settings, service)
    except appconfig.AppConfigError:
        return None


def _stored(gc: GitCrud, name: str) -> dict | None:
    """The overlay the deploy repo holds, None where there is none that loads."""
    try:
        return gc.get(instances.HELMVARS_CLASS, name)
    except (ResourceNotFoundError, OSError, *STORED_YAML_ERRORS):
        return None


def _unread_contract(judged: Iterable[str] = _NEEDS) -> str:
    """Why one of the *judged* apps' config contracts cannot be read, empty where all can."""
    for service in judged:
        try:
            contract.contract(service)
        except contract.ContractError as exc:
            return str(exc)
    return ""


def _with_sites(tenancy: Tenancy) -> Tenancy:
    """*tenancy*, with its sites counted while the receiver's contract cannot be read."""
    if tenancy.relays_read or not _unread_contract((RECEIVER,)):
        return tenancy
    return replace(tenancy, relays_read=True)


def _relay_held(gc: GitCrud) -> bool:
    """Whether a relay credential exists, or a file that would say cannot be read."""
    # At call time: the source registry reads this package.
    from dfe_engine.source.registry import current_tenancy

    try:
        tenancy = current_tenancy()
    except Exception as exc:  # a parse, a shape or a read failure all leave the question open
        logger.error("The ingest credentials cannot be read", error=str(exc))
        return True
    if tenancy is None:
        return gc.relays_without_orgs
    return _with_sites(tenancy).takes_relays or bool(
        tenancy.unreadable or tenancy.unreadable_credentials
    )


def _still_held(names: set[str]) -> tuple[set[str], frozenset[str]]:
    """Those of *names* a sync would bind again, or all of them where that cannot be told.

    Returns:
        The names, and the ids of the credential files that do not load where one of
        those files is why a name is kept.
    """
    # At call time: the source registry reads this package.
    from dfe_engine.source.registry import current_tenancy

    none: frozenset[str] = frozenset()
    if not names:
        return names, none
    try:
        tenancy = current_tenancy()
    except Exception:  # _relay_held has logged it
        return names, none
    if tenancy is None:
        return names, none
    sites, broken = _with_sites(tenancy), tenancy.unreadable_credentials
    kept = names & sites.relay_blocks(unread=broken).keys()
    return kept, broken if kept - sites.relay_blocks().keys() else none


def require_safe_change(
    gc: GitCrud, artifacts: Mapping[str, str | bytes], deletions: Sequence[str]
) -> None:
    """Refuse a change that adds a setting a remote site's records are not safe under.

    Args:
        gc: The deploy repo, holding the tree the change goes onto.
        artifacts: The files the change writes, by repo path.
        deletions: The repo paths it removes.

    Raises:
        RelayDeliveryError: A ``relay`` credential exists and the change adds a fault.
    """
    settings = appconfig.write_settings()
    if settings is None or not _is_delivered(settings):
        return
    changed = _changed_overlays(gc, artifacts, deletions)
    # Without a remote site nothing below can refuse, so no overlay is read for it.
    if not changed or not _relay_held(gc):
        return
    found: dict[str, dict[str, str]] = {}
    first_site = False
    for service, before, after in _replaced(gc, settings, changed):
        if faults := _added_faults(service, before, after, settings):
            found.setdefault(service, {}).update(faults)
        if service == RECEIVER:
            base = _base(service, settings)
            first_site = first_site or bool(
                _bound_sites(after, settings, base) and not _bound_sites(before, settings, base)
            )
    if first_site:
        # The receiver's own faults are found above, over a base that may not read.
        others = [service for service in _NEEDS if service != RECEIVER]
        found.update(_deployed_faults(gc, settings, others, changed))
    if found:
        raise _unsafe(found)


def require_derived_bindings(gc: GitCrud, artifacts: Mapping[str, str | bytes]) -> None:
    """Refuse a change that adds or changes an override of the compiled ingest bindings.

    Args:
        gc: The deploy repo, holding the tree the change goes onto.
        artifacts: The files the change writes, by repo path.

    Raises:
        RefusedConfigError: A written overlay holds an override the stored one does not.
    """
    settings = appconfig.write_settings()
    for name, doc in _changed_overlays(gc, artifacts, ()).items():
        service = _service(name, doc or {}, settings)
        if doc and contract.binding_overrides(doc, service):
            stored = _stored(gc, name) or {}
            # An override another app's overlay held covered nothing.
            if _service(name, stored, settings) != service:
                stored = {}
            contract.check_binding_overrides(doc, stored, service)


def _changed_overlays(
    gc: GitCrud, artifacts: Mapping[str, str | bytes], deletions: Sequence[str]
) -> dict[str, dict | None]:
    """Each deployed overlay a change writes, as it would read, and None for one it removes."""
    cls = gc.registry.get(instances.HELMVARS_CLASS)

    def name_of(path: str) -> str | None:
        folder, _, file = path.rpartition("/")
        name = file.removesuffix(cls.suffix)
        if folder != cls.directory or name == file:
            return None
        return name if instances.is_deployed_overlay(name) else None

    changed: dict[str, dict | None] = {name: None for path in deletions if (name := name_of(path))}
    for path, content in artifacts.items():
        if name := name_of(path):
            text = content.decode() if isinstance(content, bytes) else content
            changed[name] = yaml_load_string_scoped(text) or {}
    return changed


def _is_per_config(service: str) -> bool:
    return APP_CATALOGUE[service].multiplicity is Multiplicity.PER_CONFIG


def _rendered(service: str, names: Iterable[str]) -> list[str]:
    """The overlays Compose runs *service* from, in instance order.

    A ``per_config`` app has a container for each. Any other has one, from the first by name.
    """
    mine = sorted(
        (app.instance, name)
        for name in names
        if (app := instances.parse_overlay_name(name)) and app.service == service
    )
    return [name for _, name in (mine if _is_per_config(service) else mine[:1])]


def _replaced(
    gc: GitCrud, settings: Any, changed: dict[str, dict | None]
) -> Iterator[tuple[str, dict | None, dict | None]]:
    """Each judged container a change reaches, with what it runs now and would run after.

    None before is one the change brings in, and None after is an undeployed app.
    """
    if _on_compose(settings):
        stored = set(gc.list(instances.HELMVARS_CLASS))
        removed = {name for name, doc in changed.items() if doc is None}
        left = (stored | changed.keys()) - removed
        for service in _NEEDS:
            now, then = _rendered(service, stored), _rendered(service, left)
            # An app with no overlay has one container, on the base config alone.
            for name in then or [""]:
                if name in now and name not in changed:
                    continue
                if name and name not in now and _is_per_config(service):
                    yield service, None, changed[name] or {}
                    continue
                was = name if name in now else next(iter(now), "")
                before = (_stored(gc, was) if was else None) or {}
                after = None
                if name:
                    after = (changed[name] if name in changed else _stored(gc, name)) or {}
                if (after or {}) != before:
                    yield service, before, after
        return
    # A removed overlay takes its app with it, so only a written one can add a fault.
    for name, doc in changed.items():
        if doc is None or (service := _service(name, doc, settings)) not in _NEEDS:
            continue
        before = _stored(gc, name)
        if before is not None and _service(name, before, settings) != service:
            before = None
        yield service, before, doc


def _added_faults(
    service: str, before: dict | None, after: dict | None, settings: Any
) -> dict[str, str]:
    """The faults *after* has that *before* did not, None being an undeployed app."""
    base = _base(service, settings)
    undeployed, after = after is None, after or {}
    was, now = (_bound_sites(doc, settings, base) for doc in (before, after))
    faults = _faults(service, after, settings, base, bound=bool(was))
    if before is None:
        return faults
    # Until its config holds a remote site, the receiver confirms nothing to one.
    if faults and not (service == RECEIVER and now and not was):
        standing = _faults(service, before, settings, base, bound=bool(was))
        old, new = _env_texts(before, settings), _env_texts(after, settings)
        for fault in standing.keys() & faults.keys():
            # A refused name stands only at the value it had.
            name = fault.removeprefix("extraEnv.")
            if old.get(name) == new.get(name):
                del faults[fault]
    # With no receiver a site keeps its records on its own disk.
    if service == RECEIVER and not undeployed:
        kept, broken = _still_held(was - now)
        if kept:
            unread = f", and {unread_files(broken)} can't be read" if broken else ""
            faults[_BINDINGS] = (
                f"{_BINDINGS} has to keep every site the engine holds a credential for{unread}"
            )
    return faults


def require_safe_apps(gc: GitCrud, settings: Any) -> None:
    """Refuse a new ``relay`` credential the deployed apps could lose records for.

    Raises:
        RelayDeliveryError: An app has a fault, or the remote or a file cannot be read.
    """
    if not _is_delivered(settings):
        return
    # Asks the remote again, where a request otherwise keeps the head it first took.
    if not gc.repo.follow_remote():
        raise RelayDeliveryError(
            "The deploy remote does not answer, so the engine cannot tell whether a remote "
            "site's records are safe"
        )
    if found := _deployed_faults(gc, settings, _NEEDS):
        raise _unsafe(found)


def standing_fault(gc: GitCrud, settings: Any) -> str:
    """Why the deployed apps could lose a remote site's records, however the fault got there.

    A review merged on the forge lands with no write here to refuse.

    Returns:
        The reason, empty where there is none or no ``relay`` credential exists.
    """
    if not _is_delivered(settings):
        return ""
    try:
        why = _refusal(_deployed_faults(gc, settings, _NEEDS))
    except RelayDeliveryError as exc:
        why = str(exc)
    return why if why and _relay_held(gc) else ""


def _deployed_faults(
    gc: GitCrud,
    settings: Any,
    judged: Iterable[str],
    changed: Mapping[str, dict | None] | None = None,
) -> dict[str, dict[str, str]]:
    """Every fault of the *judged* apps as deployed, once *changed* lands.

    Raises:
        RelayDeliveryError: A contract, an overlay or a base config cannot be read.
    """
    if unread := _unread_contract():
        raise RelayDeliveryError(
            f"{unread}, so the engine cannot tell whether a remote site's records are safe"
        )
    found: dict[str, dict[str, str]] = {}
    for service, deployed in _deployed_docs(gc, settings, judged, changed or {}).items():
        base = _base(service, settings)
        if base is None:
            path = Path(str(settings.deployment.app_config_base_dir).strip()) / f"{service}.yaml"
            raise RelayDeliveryError(
                f"{path} cannot be read, so the engine cannot tell whether a remote site's "
                "records are safe"
            )
        # With no overlay a Compose app runs the base config.
        for doc in deployed or ([{}] if _on_compose(settings) else []):
            if faults := _faults(service, doc, settings, base):
                found.setdefault(service, {}).update(faults)
    return found


def _deployed_docs(
    gc: GitCrud, settings: Any, judged: Iterable[str], changed: Mapping[str, dict | None]
) -> dict[str, list[dict]]:
    """The overlays each of the *judged* apps runs once *changed* lands.

    Raises:
        RelayDeliveryError: One that cannot be read may be a judged app's.
    """
    docs: dict[str, list[dict]] = {service: [] for service in judged}
    stored = {n for n in gc.list(instances.HELMVARS_CLASS) if instances.is_deployed_overlay(n)}
    names = sorted((stored | changed.keys()) - {n for n, doc in changed.items() if doc is None})
    if _on_compose(settings):
        names = [name for service in docs for name in _rendered(service, names)]
    for name in names:
        doc = changed[name] if name in changed else _stored(gc, name)
        service = _service(name, doc or {}, settings)
        # An overlay that does not load could name any app, unless its name says which.
        if doc is None and (service in docs or service not in APP_CATALOGUE):
            raise RelayDeliveryError(
                f"The {name} overlay cannot be read, so the engine cannot tell whether a remote "
                "site's records are safe"
            )
        if doc is not None and service in docs:
            docs[service].append(doc)
    return docs


def _unsafe(found: dict[str, dict[str, str]]) -> RelayDeliveryError:
    settings = [setting for faults in found.values() for setting in faults]
    return RelayDeliveryError(_refusal(found), settings)


def _refusal(found: dict[str, dict[str, str]]) -> str:
    """One sentence for each app, naming each setting that has to change."""
    return ". ".join(
        f"With a relay credential, {service} could lose a remote site's records: "
        f"{'; '.join(faults.values())}"
        for service, faults in found.items()
    )
