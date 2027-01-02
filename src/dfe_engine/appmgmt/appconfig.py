#  Project:      dfe-engine
#  File:         appmgmt/appconfig.py
#  Purpose:      Render an app's native config file where no chart does it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The step a chart performs on Kubernetes, performed here where there is none.

An app instance IS its values overlay, and on Kubernetes the app's own chart
turns that overlay into a ConfigMap the pod mounts. A Compose deployment runs no
chart, so the overlay stopped at the deploy repo: the engine wrote the receiver's
compiled routing and the running receiver never saw it.

This module is that missing step. For each app the deployment runs it merges the
instance overlay's ``config:`` block over the base config the deployment injected
and writes the app's own config file into one directory per app, which Compose
mounts read-only into the container. The base is the deployment's - brokers,
warehouse credentials, the dead-letter spool - and never reaches the deploy repo;
the overlay is the governed half and wins wherever the two name the same key.
A key whose merged value is null is left out of the file (``without_nulls``).

A per-config app gets one directory per INSTANCE - ``<service>/<instance>/`` -
because it runs one container per source and they must not read each other's
config. The names are also written to ``<service>.instances`` beside the env
files, which is the one host-visible thing the engine writes on Compose: the
deployer reads it to declare a container per instance, the way the layer2-apps
ApplicationSet reads an Application per overlay on Kubernetes.

A per-config app declaring ``shared_instance`` runs ONE container for every
instance instead, so it gets one file at its app directory with each instance's
block at that path merged into it, and no index.

Two facts make it generic. Which file an app reads is the manifest's
``consumes.config``, and how a rendered file set reaches the app is the file
set's ``dir_setting`` (one directory) or ``entries_path`` (one entry per file),
so an app joins by being declared rather than by a branch here.

The overlay's ``extraEnv:`` block is rendered the same way, into one env file per
Compose service - per instance for a per-config app - that Compose reads as a
second ``env_file`` entry. Kubernetes needs neither step: there the app's chart
turns both blocks into a ConfigMap and container environment, and this module
does nothing at all.

Nothing restarts a container. A write the app cannot take in place is REPORTED,
with the command that applies it, because a Compose stack's supervisor is the
operator and an engine holding the docker socket would be a second one.
"""

import copy
import fcntl
import os
import shutil
import stat
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from scalo.logger import logger

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.engine import ResourceNotFoundError, del_path, get_path, set_path
from dfe_engine.orgs.ingest_credentials import LISTENER_SECTIONS, IngestListener
from dfe_engine.yaml_utils import (
    STORED_YAML_ERRORS,
    YAMLError,
    deep_merge,
    yaml_dump_string,
    yaml_load,
    yaml_load_string,
)

from . import files, instances
from .catalogue import (
    APP_CATALOGUE,
    AppDescriptor,
    ConsumedFileSet,
    Multiplicity,
    ReloadMode,
    render_source_binding,
)
from .scaling import DeployTarget, runs_fixed_containers

CONFIG_ROOT = "config"
"""The overlay key holding what becomes the app's own config file.

Every ``dir_setting`` and ``entries_path`` in the manifest is an OVERLAY path,
so it carries this prefix. The rendered file is the block itself, and the prefix
comes off on the way in.
"""

ENV_ROOT = "extraEnv"
"""The overlay key holding environment names no app's contract declares.

A sibling of ``config:`` rather than a branch of it: the app's own schema decides
what belongs under ``config:``, and this block exists for what it does not know
about. On Kubernetes the app's chart renders it. Here it becomes a file.
"""

CUSTOM_ENV_SUFFIX = ".custom.env"
"""One file per Compose service, so two instances of one app never share one."""

CUSTOM_ENV_MODE = 0o640
"""Owner writes, the env directory's group reads, nobody else sees it.

Compose reads ``env_file`` and the deployer reads the instance index as whichever
operator runs them, rarely the engine's own user, so the group is how a file reaches them.
"""

INSTANCE_INDEX_SUFFIX = ".instances"
"""One file per per-config app, listing the instances it has rendered config for.

The deployer declares a container per line. A file with no lines is an app with
no source yet, which is a deployment that starts with none of that app running.
"""

APPLY_COMMAND = "make apply SERVICES={service}"
"""What a Compose operator runs in the deployment's checkout to apply a render.

The target re-resolves the stack before it starts anything, so it names a
per-source container this render has only just declared, which a plain
``docker compose`` call cannot: that service lives in a file only ``make``
chains.
"""

RESTART_HINT = "{command}"
"""The command alone: what an operator runs to apply a write the app cannot take in place."""

RECREATE_HINT = "recreate required: {command}"
"""Compose reads env_file at up time, so a restart keeps the old environment."""

REMOVE_HINT = "removal required: make apply"
"""Named without SERVICES, because the target then only removes the containers the index dropped."""

NOT_RENDERED = (
    "the app config was not rendered for the running containers; the engine log has the reason"
)
"""What a write answers where the render stopped before every app was written."""


class AppConfigError(RuntimeError):
    """Raised when a rendered config cannot be written."""


class OverlayConflictError(ValueError):
    """Raised when an overlay write conflicts with what this deployment already runs or holds."""

    code = "conflict"
    """The refusal code a route answers with."""


class SharedInstanceConflictError(OverlayConflictError):
    """Raised when an overlay write would give a shared container an instance it cannot run beside the others."""

    code = "shared_instance_conflict"


_write_settings: Callable[[], Any] | None = None
"""The deployment settings an overlay write is judged by, set by the process that writes."""


def judge_writes_by(settings: Callable[[], Any] | None) -> None:
    """Set where an overlay write reads the deployment settings from, or stop judging with None.

    The engine and the local CLI set it once they hold their settings, so the
    deploy repo's own write check knows which containers this deployment runs.
    """
    global _write_settings
    _write_settings = settings


def write_settings() -> Any | None:
    """The deployment settings an overlay write is judged by, None where nothing judges one."""
    return None if _write_settings is None else _write_settings()


def require_shared_fit(gc: GitCrud, name: str, doc: dict) -> None:
    """Refuse an instance overlay the one container its app shares here cannot take.

    Raises:
        SharedInstanceConflictError: The instance clashes with one the container runs.
    """
    settings = write_settings()
    if settings is None or not instances.is_deployed_overlay(name):
        return
    app = instances.parse_overlay_name(name)
    if app is None:
        return
    refusal = shared_refusal(gc, app.descriptor, app.instance, doc, settings)
    if refusal:
        raise SharedInstanceConflictError(refusal)


def container_name(service: str, instance: str) -> str:
    """The Compose service one render runs as.

    ``<service>-<instance>`` for an instance of a per-config app, which is what
    the deployer names the container it declares from the index. The app's own
    name otherwise. Pass an empty ``instance`` for anything but a per-config app.
    """
    return f"{service}-{instance}" if instance else service


@dataclass(frozen=True, slots=True)
class RenderedApp:
    """One app's rendered config, and what taking it costs."""

    service: str
    instance: str
    """The overlay this was rendered from. Empty where the app has none yet."""

    directory: Path
    changed: bool
    restart_required: bool
    custom_env_changed: bool = False
    per_instance: bool = False
    """Whether this app runs a container per instance, which names the container."""

    created: bool = False
    """Whether this instance is new here, so no container is running it yet."""

    removed: bool = False
    """Whether this instance left the deploy repo, so its container has no config left to read."""

    not_run: str = ""
    """Why the shared container this instance would run in cannot take it. Empty where it runs."""

    apply_command: str = APPLY_COMMAND
    """The command that applies a render to one service, ``{service}`` where its name goes."""

    @property
    def container(self) -> str:
        """The Compose service carrying this render, which is what an operator acts on."""
        return container_name(self.service, self.instance if self.per_instance else "")

    @property
    def restart_hint(self) -> str:
        """The command that applies this change, or empty when none is needed."""
        if self.not_run:
            return f"not run: {self.not_run}"
        if self.removed:
            if self.apply_command == APPLY_COMMAND:
                return REMOVE_HINT
            return f"removal required: stop and remove the {self.container} container"
        # A changed env file changes the service definition, which `up` recreates
        # on, and `up` is also what CREATES the container a new instance lacks.
        if self.custom_env_changed or self.created:
            return RECREATE_HINT.format(command=self.apply_command.format(service=self.container))
        if not self.restart_required:
            return ""
        return RESTART_HINT.format(command=self.apply_command.format(service=self.container))


# Kept beside the rendered apps: the listener changes the receiver takes only at a restart.
_LISTENER_RESTARTS_FILE = ".listener-restarts.yaml"
_STORED_PREFIXES = ("restart required: ", "recreate required: ")


@dataclass(frozen=True, slots=True)
class ListenerRestart:
    """A change to whether a listener needs a token, not yet taken by a restart."""

    since: float
    """When the changed config was rendered, as a Unix time."""

    command: str
    """What applies it."""

    telemetry_name: str
    """The name the receiver reports under, whose start time says whether it has restarted."""


def listener_restarts(settings: Any) -> dict[IngestListener, ListenerRestart]:
    """The restarts recorded for the receiver's listeners, none where no chart is stood in for."""
    if not enabled(settings):
        return {}
    path = _out_root(settings) / _LISTENER_RESTARTS_FILE
    try:
        held = yaml_load(path) if path.is_file() else None
        restarts = {name: ListenerRestart(**entry) for name, entry in (held or {}).items()}
        return {name: _bare_command(restart) for name, restart in restarts.items()}
    except (OSError, YAMLError, TypeError, AttributeError, ValueError) as exc:
        logger.warning("listener restarts not read", path=str(path), error=str(exc))
        return {}


def _bare_command(restart: ListenerRestart) -> ListenerRestart:
    """*restart* with its time as a number and any stored prefix taken off its command."""
    command = restart.command
    for prefix in _STORED_PREFIXES:
        command = command.removeprefix(prefix)
    return replace(restart, command=command, since=float(restart.since))


@contextmanager
def _restarts_held(out_root: Path) -> Generator[None]:
    """Hold the restart record across a read and its write, where the directory lets it."""
    try:
        lock = (out_root / f"{_LISTENER_RESTARTS_FILE}.lock").open("a")
    except OSError:
        yield
        return
    with lock:
        with suppress(OSError):
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def drop_listener_restarts(settings: Any, taken: Mapping[IngestListener, ListenerRestart]) -> None:
    """Forget each restart in *taken* that is still stored as it was read."""
    out_root = _out_root(settings)
    with _restarts_held(out_root):
        held = listener_restarts(settings)
        for listener, restart in taken.items():
            if held.get(listener) == restart:
                del held[listener]
        _write_listener_restarts(out_root, held)


def _write_listener_restarts(out_root: Path, held: dict[IngestListener, ListenerRestart]) -> None:
    """Store *held*. A directory that refuses it costs the report, never the render."""
    path = out_root / _LISTENER_RESTARTS_FILE
    try:
        _atomic_write(path, yaml_dump_string({name: asdict(r) for name, r in held.items()}))
    except OSError as exc:
        _report_unwritable(path.name, out_root, exc)


# Their gRPC ports check a token only where they started with one to check.
_AUTH_SWITCHED_AT_START: tuple[IngestListener, ...] = ("grpc", "otlp")


def _auth_block(rendered: str, listener: IngestListener) -> Any:
    """A bearer listener's auth block in a rendered receiver config."""
    try:
        loaded = yaml_load_string(rendered)
    except STORED_YAML_ERRORS:  # an unreadable previous render shows no listener closed
        return None
    config = loaded if isinstance(loaded, dict) else {}
    return get_path(config, f"{LISTENER_SECTIONS[listener]}.auth")


def _auth_modes(rendered: str) -> dict[IngestListener, str]:
    """Each bearer listener's auth mode in a rendered receiver config."""
    blocks = {listener: _auth_block(rendered, listener) for listener in LISTENER_SECTIONS}
    return {
        listener: block.get("mode", "none") if isinstance(block, dict) else "none"
        for listener, block in blocks.items()
    }


def _judge_auth_switches(
    held: dict[IngestListener, ListenerRestart],
    previous: str,
    rendered: str,
    pending: ListenerRestart,
) -> bool:
    """Bring *held* up to this render, and say whether a listener's auth now waits on a restart.

    A switch back still waits: the receiver may have restarted on the auth in between.
    """
    before, after = _auth_modes(previous), _auth_modes(rendered)
    owed = False
    for listener in _AUTH_SWITCHED_AT_START:
        switched = (before[listener] != "none") != (after[listener] != "none")
        edited = _auth_block(previous, listener) != _auth_block(rendered, listener)
        if switched or (listener in held and edited):
            held[listener] = pending
            owed = True
    return owed


def enabled(settings: Any) -> bool:
    """Whether this deployment renders its apps' config files itself.

    True only where BOTH halves are in place: a target with no chart to do it,
    and a deployer that named the directory its containers mount. A Compose
    stack that wires neither is reported as applying no routing rather than
    claiming a delivery it does not make.
    """
    if DeployTarget(settings.deployment.target) is not DeployTarget.DOCKER:
        return False
    return bool(str(settings.deployment.app_config_dir or "").strip())


def apply_command(settings: Any) -> str:
    """The command an operator runs to apply a render to one service here.

    A deployer with no checkout names its own, so the hint never sends an operator
    to a Makefile that is not there.
    """
    named = str(settings.deployment.apply_command or "").strip()
    return named or APPLY_COMMAND


def _out_root(settings: Any) -> Path:
    return Path(str(settings.deployment.app_config_dir).strip())


def _mount_root(settings: Any) -> str:
    """Where the APPS see the rendered tree.

    A different path from the one written to, because the engine and the app
    mount the same directory at their own paths. A deployer that names only one
    is saying they are the same.
    """
    return str(settings.deployment.app_config_mount or settings.deployment.app_config_dir).strip()


def base_config(settings: Any, service: str) -> dict[str, Any]:
    """The deployment's own config for this app, or an empty base where it names none.

    Injected rather than stored: brokers, warehouse credentials and spool paths
    belong to the deployment, and a copy of them in the deploy repo would be a
    second place to keep them right.

    Raises:
        AppConfigError: The file is there and cannot be read as a mapping.
    """
    base_dir = str(settings.deployment.app_config_base_dir or "").strip()
    if not base_dir:
        return {}
    path = Path(base_dir) / f"{service}.yaml"
    if not path.is_file():
        return {}
    try:
        loaded = yaml_load(path)
    except (OSError, *STORED_YAML_ERRORS) as exc:
        raise AppConfigError(f"{path} cannot be read, so {service} has no config") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise AppConfigError(f"{path} does not hold a mapping, so it is not a config for {service}")
    return dict(loaded)


def _config_block(doc: dict) -> dict[str, Any]:
    """The overlay's ``config:`` block, which is what the app reads."""
    block = doc.get(CONFIG_ROOT)
    return dict(block) if isinstance(block, dict) else {}


def delivered_configs(
    gc: GitCrud, settings: Any, instance: instances.AppInstance
) -> list[dict[str, Any]]:
    """Each copy of *instance*'s config the engine holds, shaped as an overlay.

    The overlay in the deploy repo, with ``configOverrides`` merged over it where a
    chart merges them, and on Compose also the file the engine renders. Empty on a
    Compose stack with no ``app_config_dir``, where nothing delivers an overlay.

    Raises:
        ResourceNotFoundError: The instance has no overlay.
        OSError: A file cannot be read.
        YAMLError: A file cannot be loaded.
    """
    doc = instances.read_overlay(gc, instance)
    if DeployTarget(settings.deployment.target) is not DeployTarget.DOCKER:
        overrides = doc.get("configOverrides")
        config = _config_block(doc)
        if isinstance(overrides, dict):
            config = deep_merge(config, overrides)
        return [{CONFIG_ROOT: config}]
    held = [{CONFIG_ROOT: _config_block(doc)}]
    if not enabled(settings):
        return []
    app = instances.descriptor(instance.service)
    target = _out_root(settings) / _leaf(app, instance) / app.config_file
    return [*held, {CONFIG_ROOT: yaml_load_string(target.read_text(encoding="utf-8"))}]


def _leaf(app: AppDescriptor, instance: instances.AppInstance | None) -> str:
    """Where under the render root *instance*'s config goes."""
    if app.multiplicity is Multiplicity.PER_CONFIG and instance is not None:
        return f"{app.service}/{instance.instance}"
    return app.service


def custom_env(doc: dict) -> dict[str, Any]:
    """The overlay's ``extraEnv:`` block, which becomes container environment."""
    block = doc.get(ENV_ROOT)
    return dict(block) if isinstance(block, dict) else {}


def custom_env_dir(settings: Any) -> Path | None:
    """The directory this deployment's containers read their env files from.

    Named only by a deployer that has no chart to render ``extraEnv`` for it, so
    an unset value is how Kubernetes says the chart does that job instead.
    """
    named = str(settings.deployment.app_env_dir or "").strip()
    return Path(named) if named else None


def _env_line(key: str, value: Any) -> str:
    """One ``KEY=value`` line, with a bool spelled the way an app parses one."""
    if isinstance(value, bool):
        return f"{key}={'true' if value else 'false'}\n"
    if value is None:
        return f"{key}=\n"
    return f"{key}={value}\n"


def render_custom_env(env: dict[str, Any]) -> str:
    """The env file one container reads for *env*, a line to a key in key order."""
    return "".join(_env_line(key, value) for key, value in sorted(env.items()))


def _share_with_directory_group(handle: int, directory: Path) -> None:
    """Give an open file its directory's group, or say how to where this process cannot.

    A directory with the setgid bit has already done it, and then there is nothing
    to change. Otherwise only a member of that group may hand a file to it, and a
    file left on the engine's own group is one the operator's Compose and deployer
    cannot read.
    """
    group = directory.stat().st_gid
    if os.fstat(handle).st_gid == group:
        return
    try:
        os.fchown(handle, -1, group)
    except PermissionError as exc:
        logger.warning(
            "a file in the app env directory cannot take its directory's group, so an "
            "operator in that group cannot read it",
            directory=str(directory),
            group=group,
            error=str(exc),
            fix=f"run the engine with {group} as a supplementary group "
            "(Compose: group_add), or give the directory a group the engine holds",
        )


def _write_group_readable(path: Path, content: str) -> None:
    """Replace ``path`` in one step with a file its directory's group can read."""
    tmp = path.with_name(f".{path.name}.tmp")
    handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, CUSTOM_ENV_MODE)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        # Set again, because the umask narrows the mode os.open creates with.
        os.fchmod(handle, CUSTOM_ENV_MODE)
        # Before the content, so the credentials never sit on a group they are not for.
        _share_with_directory_group(handle, path.parent)
        out.write(content)
    tmp.replace(path)


def _report_unwritable(what: str, directory: Path, error: OSError) -> None:
    """Report a directory the deployer named and this engine cannot write.

    The config render is what the containers read and must survive it: the env
    directory is the operator's own checkout, so a mode or an owner there is
    theirs to fix and must not cost every app its config.
    """
    logger.warning(
        "the directory this deployment names for its app env files cannot be written",
        wrote=what,
        directory=str(directory),
        error=str(error),
    )


def write_custom_env(settings: Any, container: str, env: dict[str, Any]) -> bool:
    """Write one container's custom environment where it reads it.

    ``container`` is the Compose service name (``container_name``), so each
    instance of a per-config app gets a file of its own.

    Returns whether the file changed, because a Compose service takes a new
    env_file on ``up`` and not on ``restart``, so the operator has to be told
    which of the two applies.

    Group-readable and no wider: an operator writes credentials here, the file
    sits in their own checkout rather than in the deploy repo, and Compose reads
    it as that operator rather than as the engine.
    """
    directory = custom_env_dir(settings)
    if directory is None:
        return False
    target = directory / f"{container}{CUSTOM_ENV_SUFFIX}"
    rendered = render_custom_env(env)
    # An app that has never had a custom key gets no file at all, so a fresh stack
    # does not hand its operator one recreate command per app before it has run.
    if not rendered and not target.is_file():
        return False
    # Any other mode is rewritten, so a file an earlier engine wrote 0600 reaches Compose.
    if (
        target.is_file()
        and stat.S_IMODE(target.stat().st_mode) == CUSTOM_ENV_MODE
        and target.read_text(encoding="utf-8", errors="replace") == rendered
    ):
        return False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _write_group_readable(target, rendered)
    except OSError as exc:
        _report_unwritable(target.name, directory, exc)
        return False
    return True


def without_nulls(value: Any) -> Any:
    """A copy of ``value`` with every mapping key whose value is None left out, at any depth.

    A strict YAML parser refuses a null for a Rust String field and stops the app at
    startup, while a key left out takes the field's own default, which is what Helm
    makes of a null that clears a chart default on Kubernetes. A None that is a list
    entry stays, so no entry moves position.

    Args:
        value: A merged config, or any part of one.

    Returns:
        The same shape with the null-valued keys gone. ``value`` itself is not changed.
    """
    if isinstance(value, dict):
        return {key: without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [without_nulls(item) for item in value]
    return value


def _inner_path(path: str) -> str:
    """A manifest dot-path as it reads INSIDE the rendered file."""
    prefix = f"{CONFIG_ROOT}."
    return path[len(prefix) :] if path.startswith(prefix) else path


def _enable_reload(app: AppDescriptor, config: dict[str, Any]) -> bool:
    """Turn the app's config watcher on where it ships off, and say whether it reloads.

    A value the deployment already set is kept, so an operator can pin the app;
    one set false then costs a restart per change, which is what is reported.
    """
    if not app.hot_reload:
        return False
    if not app.reload_setting:
        return True
    inner = _inner_path(app.reload_setting)
    current = get_path(config, inner, default=None)
    if current is None:
        set_path(config, inner, True)
        return True
    return current is True


def _write_file_set(directory: Path, entries: list[files.AppFile]) -> bool:
    """Replace the set's directory with exactly what the overlay carries.

    Replaced rather than updated: a program deleted from the overlay has to
    leave the directory too, and dfe-transform-vrl compiles every ``.vrl`` it
    finds into one program, so a leftover file keeps running.

    Created for an empty set too: the config names the directory whatever it
    holds, and both transform apps refuse a ``transforms.dir`` that is not one.

    Returns whether the files changed. An empty directory appearing where there
    was none is not a change, because the app finds no file in it either way.
    """
    wanted = {entry.name: entry.content for entry in entries}
    existed = directory.is_dir()
    if existed:
        present = {
            p.name: p.read_text(encoding="utf-8", errors="replace")
            for p in directory.iterdir()
            if p.is_file()
        }
        if present == wanted:
            return False
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in wanted.items():
        (directory / name).write_text(content, encoding="utf-8")
    return existed or bool(wanted)


def _apply_file_sets(
    app: AppDescriptor,
    doc: dict,
    config: dict[str, Any],
    app_dir: Path,
    mount_dir: str,
) -> list[ConsumedFileSet]:
    """Render every declared file set and point the config at what was written.

    Returns the sets whose content changed, so the caller can say whether the
    app can take the change where it stands.
    """
    changed: list[ConsumedFileSet] = []
    for file_set in app.files:
        entries = files.list_files(doc, file_set)
        directory = app_dir / file_set.name
        if _write_file_set(directory, entries):
            changed.append(file_set)
        mounted = f"{mount_dir}/{file_set.name}"
        if file_set.dir_path:
            set_path(config, _inner_path(file_set.dir_path), mounted)
        elif file_set.entries_path:
            _apply_entries(config, file_set, entries, mounted)
        elif file_set.mount_path and entries:
            moved = {f"{file_set.mount_path}/{e.name}": f"{mounted}/{e.name}" for e in entries}
            for key, value in config.items():
                config[key] = _repointed(value, moved)
    return changed


def _repointed(value: Any, moved: Mapping[str, str]) -> Any:
    """*value*, with each path in *moved* replaced wherever it is named whole."""
    if isinstance(value, dict):
        return {key: _repointed(item, moved) for key, item in value.items()}
    if isinstance(value, list):
        return [_repointed(item, moved) for item in value]
    return moved.get(value, value) if isinstance(value, str) else value


def _apply_entries(
    config: dict[str, Any], file_set: ConsumedFileSet, entries: list[files.AppFile], mounted: str
) -> None:
    """Name each rendered file in the app's own entry list, keeping what it declares.

    An entry the config already names is left alone: that one carries the
    author's key columns, and replacing it with a derived entry would turn every
    lookup into a full scan. The name is the file name without its extension,
    which is the name a program looks the table up by.

    An entry whose path sits under the set's ``mount_path`` names the file where
    a chart mounts it, so it is pointed at this render's directory instead.

    A declared entry whose path sits in this set's directory and names a file the
    set no longer carries is kept and warned about: this render just rewrote that
    directory, so the path is known to be dead, while an entry pointing anywhere
    else may name a file the app receives another way.
    """
    inner = _inner_path(file_set.entries_path)
    declared = config
    for part in inner.split("."):
        declared = declared.get(part) if isinstance(declared, dict) else None
        if declared is None:
            break
    existing = [
        _remounted(entry, file_set.mount_path, mounted)
        for entry in (declared if isinstance(declared, list) else [])
    ]
    carried = {entry.name for entry in entries}
    for entry in existing:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not path.startswith(f"{mounted}/"):
            continue
        missing = path.removeprefix(f"{mounted}/")
        if missing not in carried:
            logger.warning(
                "a declared entry names a file this set no longer carries",
                file_set=file_set.name,
                entry=entry.get("name"),
                missing_file=missing,
                path=path,
            )
    named = {e.get("name") for e in existing if isinstance(e, dict)}
    derived: list[dict[str, str]] = []
    for entry in entries:
        if files.table_name(entry.name) not in named:
            derived.append(
                {"name": files.table_name(entry.name), "path": f"{mounted}/{entry.name}"}
            )
            named.add(files.table_name(entry.name))
    if existing or derived:
        set_path(config, inner, existing + derived)


def _remounted(entry: Any, mount_path: str, mounted: str) -> Any:
    """An entry naming a file under ``mount_path``, re-pointed at ``mounted``. Any other as is."""
    if not mount_path or not isinstance(entry, dict):
        return entry
    path = entry.get("path")
    if not isinstance(path, str) or not path.startswith(f"{mount_path}/"):
        return entry
    return {**entry, "path": f"{mounted}/{path.removeprefix(f'{mount_path}/')}"}


def _instances_for(gc: GitCrud, app: AppDescriptor) -> list[instances.AppInstance | None]:
    """Every overlay this app runs a container from here, in a stable order.

    A per-config app runs one container per source, so each of its overlays is
    rendered into a directory of its own and the deployer declares a container
    per name. A single-deployment app runs one container whatever the deploy repo
    holds, so a second overlay for it is a manifest and a repo that disagree: the
    first is used and the rest are named in the log rather than silently applied.

    ``None`` is an app with no overlay at all, which still renders the
    deployment's own base config for a container the profile started idle.
    """
    deployed = instances.list_instances(gc, service=app.service)
    if not deployed:
        return [None]
    if app.multiplicity is Multiplicity.PER_CONFIG:
        return list(deployed)
    if len(deployed) > 1:
        logger.warning(
            "more overlays than this target runs containers for; the rest are not rendered",
            app=app.service,
            rendered=deployed[0].instance,
            ignored=[i.instance for i in deployed[1:]],
        )
    return [deployed[0]]


def write_instance_index(settings: Any, service: str, names: list[str]) -> None:
    """Record which instances of a per-config app have rendered config here.

    The one host-visible thing the engine writes on Compose: the deployer reads
    it to declare a container per name, the way the layer2-apps ApplicationSet
    reads an Application per overlay on Kubernetes. Written even when empty, so a
    deployment whose last source of this kind went away stops declaring one.
    """
    directory = custom_env_dir(settings)
    if directory is None:
        return
    target = directory / f"{service}{INSTANCE_INDEX_SUFFIX}"
    rendered = "".join(f"{name}\n" for name in names)
    if target.is_file() and target.read_text(encoding="utf-8", errors="replace") == rendered:
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # A rename needs write on the directory only, so it replaces an index the operator created.
        _write_group_readable(target, rendered)
    except OSError as exc:
        _report_unwritable(target.name, directory, exc)


def _clear_app_level_custom_env(settings: Any, app: AppDescriptor) -> None:
    """Empty a per-config app's app-level custom env file, if one is sitting there.

    Engine versions before per-instance env files wrote every instance's keys
    into this name, and a generated Compose instance still extends the base
    service that reads it, so a file left over from one of those versions
    reaches the base container and every instance under it. A per-config app
    never writes this name itself once instances exist, so nothing else clears
    it.
    """
    if write_custom_env(settings, app.service, {}):
        logger.info(
            "cleared a leftover app-level custom env file superseded by per-instance files",
            app=app.service,
        )


def shares_one_container(app: AppDescriptor, settings: Any) -> bool:
    """Whether every instance of *app* runs in one container here, from one merged file."""
    return bool(app.shared_instance) and runs_fixed_containers(
        DeployTarget(settings.deployment.target)
    )


def reporting_name(app: instances.AppInstance, settings: Any) -> str:
    """The OTel ``service.name`` *app*'s instance reports under in this deployment.

    One shared container serves every instance of its app and reports under the app's
    own name. Anywhere else the instance reports under the name it is deployed as.
    """
    if shares_one_container(app.descriptor, settings):
        return app.service
    return app.telemetry_name


def start_command(app: instances.AppInstance, settings: Any) -> str | None:
    """The command that starts *app*'s container, or None where the deployment starts it itself."""
    if not enabled(settings):
        return None
    own_container = app.descriptor.multiplicity is Multiplicity.PER_CONFIG and (
        not shares_one_container(app.descriptor, settings)
    )
    container = container_name(app.service, app.instance if own_container else "")
    return apply_command(settings).format(service=container)


def _merge_disjoint(into: dict[str, Any], block: dict[str, Any], prefix: str) -> str:
    """Merge *block* into *into* in place, or name the first key both set differently.

    A mapping both carry is merged key by key, so two instances of a keyed family
    meet under one family. Any other value set on both sides must be the same,
    because one process reads one. *into* is left part-merged on a clash, so pass
    a copy.
    """
    for key, value in block.items():
        path = f"{prefix}.{key}"
        if key not in into:
            into[key] = copy.deepcopy(value)
        elif isinstance(into[key], dict) and isinstance(value, dict):
            clash = _merge_disjoint(into[key], value, path)
            if clash:
                return clash
        elif into[key] != value:
            return path
    return ""


def _shared_merge(
    app: AppDescriptor, docs: list[tuple[str, dict]]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Merge instance overlays, in the order given, into the one overlay a shared container runs.

    Each instance's block at ``shared_instance`` is merged in. The rest of its
    config and its ``extraEnv`` must match the first instance's, because the one
    process reads one value of each. The bindings tie an instance to its source,
    so the shared container binds to the app's own name instead.

    Returns:
        The merged overlay, empty where no instance merged, and why each
        instance left out could not be, by instance name.
    """
    merge_at = _inner_path(app.shared_instance)
    bindings = [_inner_path(path) for path in app.source_binding]
    merged: dict[str, Any] = {}
    agreed: dict[str, Any] | None = None
    first = ""
    refused: dict[str, str] = {}
    for name, doc in docs:
        config = _config_block(doc)
        block = get_path(config, merge_at, default=None)
        rest = copy.deepcopy(config)
        for path in (merge_at, *bindings):
            del_path(rest, path)
        held = {CONFIG_ROOT: rest, ENV_ROOT: custom_env(doc)}
        candidate = copy.deepcopy(merged)
        reason = ""
        if agreed is not None and held != agreed:
            reason = f"its {', '.join(_differing_keys(held, agreed))} differs from {first}'s"
        elif isinstance(block, dict):
            clash = _merge_disjoint(candidate, block, app.shared_instance)
            if clash:
                reason = f"its {clash} is already set by another source"
        if reason:
            refused[name] = (
                f"source {name!r} cannot share the one {app.service} this deployment runs: {reason}"
            )
            continue
        merged = candidate
        if agreed is None:
            agreed, first = held, name
    if agreed is None:
        return {}, refused
    config = copy.deepcopy(agreed[CONFIG_ROOT])
    set_path(config, merge_at, merged)
    for path, value in render_source_binding(app, app.service).items():
        set_path(config, _inner_path(path), value)
    return {CONFIG_ROOT: config, ENV_ROOT: agreed[ENV_ROOT]}, refused


def _contains(outer: Any, inner: Any) -> bool:
    """Whether every value *inner* sets is set the same in *outer*."""
    if isinstance(inner, dict):
        if not isinstance(outer, dict):
            return False
        return all(key in outer and _contains(outer[key], value) for key, value in inner.items())
    return outer == inner


def _running_first(
    gc: GitCrud,
    app: AppDescriptor,
    settings: Any,
    *,
    leave_out: str = "",
    unread: list[str] | None = None,
) -> list[tuple[str, dict]]:
    """Every instance overlay of *app*, the ones its container already runs first.

    One that can't be read is left out and its instance added to *unread*.

    An instance runs when the file rendered last carries its whole block, so a
    newcomer that clashes is the one left out and never evicts a running one.
    Name order breaks the tie, so a render with no file yet is stable too.
    """
    merge_at = _inner_path(app.shared_instance)
    target = _out_root(settings) / app.service / app.config_file
    running: Any = None
    if target.is_file():
        running = get_path(_last_render(target), merge_at)
    docs: list[tuple[bool, str, dict]] = []
    for instance in instances.list_instances(gc, service=app.service):
        if instance.instance == leave_out:
            continue
        try:
            doc = instances.read_overlay(gc, instance)
        except ResourceNotFoundError:
            continue
        except (OSError, *STORED_YAML_ERRORS) as exc:
            logger.warning(
                "app overlay not readable", overlay=instance.overlay_name, error=str(exc)
            )
            if unread is not None:
                unread.append(instance.instance)
            continue
        block = get_path(_config_block(doc), merge_at, default=None)
        runs = running is not None and block is not None and _contains(running, block)
        docs.append((not runs, instance.instance, doc))
    return [(name, doc) for _, name, doc in sorted(docs, key=lambda d: (d[0], d[1]))]


def _as_compiled_now(
    gc: GitCrud, app: AppDescriptor, settings: Any, docs: list[tuple[str, dict]]
) -> list[tuple[str, dict]]:
    """Give each instance overlay the routing its source compiles to now.

    An overlay stored before an upgrade changed a compiled field differs from every
    new one, so it is compared as the engine would write it today. It stays as
    stored where no orgs can be read or its source no longer compiles.
    """
    # At call time: routing and the source registry read this package.
    from dfe_engine.source.reader import SourceSnapshot
    from dfe_engine.source.registry import SourceRegistry, SourceRegistryError, current_tenancy

    from . import routing

    tenancy = current_tenancy()
    if tenancy is None or not app.has_compiled_routing:
        return docs
    sources = SourceSnapshot(SourceRegistry(crud=gc))
    compiled_docs: list[tuple[str, dict]] = []
    for name, doc in docs:
        try:
            compiled = routing.compile_for(app, sources, settings, instance=name, tenancy=tenancy)
        except (SourceRegistryError, ValueError, YAMLError) as exc:
            logger.warning(
                "An instance's source does not compile, so its stored overlay is compared",
                app=app.service,
                instance=name,
                error=str(exc),
            )
        else:
            routing.apply(app, doc, compiled)
        compiled_docs.append((name, doc))
    return compiled_docs


def _keeps_routing(gc: GitCrud, app: AppDescriptor, instance: str, doc: dict) -> bool:
    """Whether *doc* leaves every derived block as the instance's stored overlay has it."""
    try:
        stored = instances.read_overlay(gc, instances.instance_of(app.service, instance))
    except (ResourceNotFoundError, OSError, *STORED_YAML_ERRORS):
        return False
    return all(
        get_path(stored, path, default=None) == get_path(doc, path, default=None)
        for path in app.routing_paths.values()
    )


def shared_refusal(gc: GitCrud, app: AppDescriptor, instance: str, doc: dict, settings: Any) -> str:
    """Why the one container this deployment runs for *app* cannot take *instance*, empty where it can.

    Judged against the instances already there, the running ones first and each
    with the routing its source compiles to now. *doc* is judged as written where
    it changes a derived block, and compiled like the others where it does not.
    """
    if not shares_one_container(app, settings) or not enabled(settings):
        return ""
    others = _running_first(gc, app, settings, leave_out=instance)
    judged = [(instance, doc)]
    if _keeps_routing(gc, app, instance, doc):
        # A copy, because *doc* is the overlay about to be written.
        judged = _as_compiled_now(gc, app, settings, [(instance, copy.deepcopy(doc))])
    docs = [*_as_compiled_now(gc, app, settings, others), *judged]
    _, refused = _shared_merge(app, docs)
    return refused.get(instance, "")


def _merged_overlay(
    gc: GitCrud, app: AppDescriptor, settings: Any, unread: list[str]
) -> tuple[dict[str, Any], list[RenderedApp]]:
    """The one overlay a shared container runs, and a ``not_run`` render per instance left out.

    An instance whose overlay can't be read is added to *unread*.
    """
    merged, refused = _shared_merge(app, _running_first(gc, app, settings, unread=unread))
    app_dir = _out_root(settings) / app.service
    not_run = [
        RenderedApp(
            service=app.service,
            instance=name,
            directory=app_dir,
            changed=True,
            restart_required=False,
            not_run=reason,
        )
        for name, reason in sorted(refused.items())
    ]
    return merged, not_run


def _last_render(target: Path) -> dict[str, Any]:
    """The config last rendered to *target*, empty where none reads."""
    if not target.is_file():
        return {}
    try:
        held = yaml_load_string(target.read_text(encoding="utf-8"))
    except STORED_YAML_ERRORS:
        return {}
    return held if isinstance(held, dict) else {}


def _held_instances(app: AppDescriptor, settings: Any) -> dict[str, Any]:
    """The instance block of the shared file rendered last, empty where none reads."""
    held = _last_render(_out_root(settings) / app.service / app.config_file)
    block = get_path(held, _inner_path(app.shared_instance), default=None)
    return block if isinstance(block, dict) else {}


def _shared_settings_moved(app: AppDescriptor, merged: dict, settings: Any) -> bool:
    """Whether *merged* changes a setting the last rendered instances all run under."""
    ours = copy.deepcopy(merged[CONFIG_ROOT])
    del_path(ours, _inner_path(app.shared_instance))
    held = _last_render(_out_root(settings) / app.service / app.config_file)
    if not _contains(held, without_nulls(ours)):
        return True
    directory = custom_env_dir(settings)
    if directory is None:
        return False
    env = directory / f"{container_name(app.service, '')}{CUSTOM_ENV_SUFFIX}"
    rendered = render_custom_env(merged.get(ENV_ROOT) or {})
    ran = env.read_text(encoding="utf-8", errors="replace") if env.is_file() else ""
    return ran != rendered


def _with_held(
    app: AppDescriptor, ours: dict[str, Any], held: dict[str, Any], keeps: Callable[[str], bool]
) -> dict[str, Any]:
    """*ours* with the families it lacks from *held*, and the keyed instances *keeps* picks."""
    block = {**held, **ours}
    for family in app.keyed_source_types:
        stanzas = held.get(family)
        if not isinstance(stanzas, dict):
            continue
        lacked = {name: stanza for name, stanza in stanzas.items() if keeps(name)}
        block[family] = {**lacked, **(ours.get(family) or {})}
        if not block[family]:
            del block[family]
    return block


def _keep_held(
    gc: GitCrud,
    app: AppDescriptor,
    settings: Any,
    merged: dict[str, Any],
    unread: list[str],
    *,
    prune: bool,
) -> bool:
    """Keep in *merged* what the shared file runs for an instance this clone can't give.

    Returns:
        Whether *merged* may be written. Where it may not, the file already there stands.
    """
    held = _held_instances(app, settings)
    if not held:
        # An unread instance may still run in a container of its own, which the index names.
        return not (unread and _listed(settings, app.service))
    if prune and not unread:
        return True
    if not merged:
        return False
    merge_at = _inner_path(app.shared_instance)
    ours = get_path(merged[CONFIG_ROOT], merge_at, default={})
    # A flat family names no instance, so the one held may be an unread instance's.
    if unread and not all(
        family in app.keyed_source_types or _contains(held.get(family, stanza), stanza)
        for family, stanza in without_nulls(ours).items()
    ):
        return False
    here = {i.instance for i in instances.list_instances(gc, service=app.service)} - set(unread)
    block = _with_held(app, ours, held, lambda name: name in unread if prune else name not in here)
    # A source kept from the last render must not run under another org's settings.
    if block != ours and _shared_settings_moved(app, merged, settings):
        return False
    set_path(merged[CONFIG_ROOT], merge_at, block)
    return True


def _differing_keys(held: dict[str, dict], agreed: dict[str, dict]) -> list[str]:
    """Each ``<root>.<key>`` whose value differs between two instances' shared halves."""
    differs: list[str] = []
    for root, block in held.items():
        other = agreed[root]
        differs.extend(
            f"{root}.{key}"
            for key in sorted(set(block) | set(other))
            if block.get(key) != other.get(key)
        )
    return differs


def _render_one(
    gc: GitCrud,
    app: AppDescriptor,
    instance: instances.AppInstance | None,
    settings: Any,
    out_root: Path,
    mount_root: str,
    *,
    doc: dict | None = None,
) -> RenderedApp:
    """Write one instance's config file and file sets, and report what taking it costs.

    ``doc`` stands in for the instance's overlay, which is how a shared container's
    merged overlay is rendered at the app's own directory.
    """
    if doc is None:
        doc = {}
        if instance is not None:
            try:
                doc = instances.read_overlay(gc, instance)
            except ResourceNotFoundError:
                doc = {}

    # A per-config app's container reads its OWN instance directory, so two
    # sources of one connector never share a config file.
    per_instance = app.multiplicity is Multiplicity.PER_CONFIG and instance is not None
    leaf = _leaf(app, instance)

    config = deep_merge(base_config(settings, app.service), _config_block(doc))
    reloads = _enable_reload(app, config)
    app_dir = out_root / leaf
    # A directory this render creates has no container reading it yet, so the
    # first write of a stack's whole app config is never a restart.
    first_write = not app_dir.exists()
    mount_dir = f"{mount_root}/{leaf}"
    changed_sets = _apply_file_sets(app, doc, config, app_dir, mount_dir)

    container = container_name(app.service, instance.instance if per_instance else "")
    env_changed = write_custom_env(settings, container, custom_env(doc))

    target = app_dir / app.config_file
    rendered = yaml_dump_string(without_nulls(config))
    previous = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
    config_changed = previous != rendered
    auth_owed = False
    judges_auth = previous is not None and app.routing_compiler == "receiver"
    # Held until the config is out, so no restart is confirmed against a file not yet written.
    with _restarts_held(out_root) if judges_auth else nullcontext():
        if judges_auth:
            name = reporting_name(instance, settings) if instance is not None else app.service
            hint = apply_command(settings).format(service=container)
            pending = ListenerRestart(since=time.time(), command=hint, telemetry_name=name)
            # Stored ahead of the config, so a stop between the two keeps the restart owed.
            records = listener_restarts(settings)
            held = dict(records)
            auth_owed = _judge_auth_switches(held, previous, rendered, pending)
            if held != records:
                _write_listener_restarts(out_root, held)
        # Rewritten when only a file set changed, so the file's mtime moves: the
        # config file is the app's trigger surface, and a program appearing in a
        # directory it already names is invisible to a watcher polling that file.
        if config_changed or changed_sets:
            app_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(target, rendered)
        if auth_owed:
            # A start before the config was out read the old one.
            published = replace(pending, since=time.time())
            _write_listener_restarts(
                out_root, {k: published if v is pending else v for k, v in held.items()}
            )

    # The manifest says which settings an app binds at startup: a hot-reloading
    # app takes a config change where it stands unless the change lands on one
    # of its restart paths, and every other app needs the process restarted.
    restart = not first_write and (
        (
            config_changed
            and (not reloads or auth_owed or _rebinds(app, previous, without_nulls(config)))
        )
        or any(fs.reload is not ReloadMode.HOT for fs in changed_sets)
    )
    # A new instance has no container yet, so the deployer creates one rather
    # than restarting anything: `up` reads the index this render just wrote.
    return RenderedApp(
        service=app.service,
        instance=instance.instance if instance is not None else "",
        directory=app_dir,
        changed=config_changed or bool(changed_sets) or env_changed,
        restart_required=restart,
        custom_env_changed=env_changed,
        per_instance=per_instance,
        created=per_instance and first_write,
        apply_command=apply_command(settings),
    )


_ABSENT = object()
"""Stands in for a path a rendered config does not carry, so absent and null differ."""


def _rebinds(app: AppDescriptor, previous: str | None, after: dict) -> bool:
    """Whether a render moves a value the app binds at startup, which its reload keeps.

    ``previous`` is parsed, so a key-order or quoting difference is not a change.
    ``after`` is the data just rendered, and it loses the app's reload paths here. A
    previous file that no longer parses is one the app may not be running, so it
    counts as a change.
    """
    if not app.restart_paths or previous is None:
        return False
    try:
        before = yaml_load_string(previous)
    except STORED_YAML_ERRORS:  # an unreadable previous render is no proof nothing moved
        return True
    before = before if isinstance(before, dict) else {}
    for path in map(_inner_path, app.reload_paths):
        for config in (before, after):
            del_path(config, path)
            parent = path.rpartition(".")[0]
            # An ancestor the removal emptied reads as absent.
            while parent and get_path(config, parent) == {}:
                del_path(config, parent)
                parent = parent.rpartition(".")[0]
    return any(
        get_path(before, _inner_path(path), _ABSENT) != get_path(after, _inner_path(path), _ABSENT)
        for path in app.restart_paths
    )


def _atomic_write(path: Path, content: str) -> None:
    """Replace ``path`` in one step, so a reader never sees a half-written config."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def renderable(settings: Any) -> list[AppDescriptor]:
    """Every app this deployment renders a config for, in a stable order.

    An app with no ``consumes.config`` reads no config file the engine renders -
    the console and the observability UI - and one this profile does not offer
    has no container here to render for.
    """
    profile = settings.deployment.profile
    return sorted(
        (a for a in APP_CATALOGUE.values() if a.config_file and a.offered_in(profile)),
        key=lambda a: a.service,
    )


def _prune_instance_dirs(app_root: Path, keep: list[str]) -> list[str]:
    """Drop the directories of instances this deployment no longer has, and name them.

    A source deleted here has to take its rendered config with it: the deployer
    reads the index to stop declaring the container, and a config left behind
    would come back the moment anything re-declared one by that name.
    """
    if not app_root.is_dir():
        return []
    wanted = set(keep)
    dropped: list[str] = []
    for path in sorted(app_root.iterdir()):
        if path.is_dir() and path.name not in wanted:
            shutil.rmtree(path)
            dropped.append(path.name)
    return dropped


def _prune_custom_env(settings: Any, service: str, keep: list[str]) -> None:
    """Remove the custom env file of each instance the index lists and ``keep`` does not.

    Read before the index is rewritten: it is the engine's own record of the
    instances it rendered, so a name leaving it is a source deleted here. That
    source's env file sits in the operator's checkout and can hold credentials,
    and no container reads it once the index drops the name.
    """
    directory = custom_env_dir(settings)
    if directory is None:
        return
    index = directory / f"{service}{INSTANCE_INDEX_SUFFIX}"
    if not index.is_file():
        return
    listed = {
        line.strip() for line in index.read_text(encoding="utf-8", errors="replace").splitlines()
    }
    for name in sorted(listed - set(keep)):
        try:
            instances.validate_instance(name)
        except instances.InvalidInstanceError:
            continue  # a line this engine never wrote names no file it owns
        target = directory / f"{container_name(service, name)}{CUSTOM_ENV_SUFFIX}"
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            _report_unwritable(target.name, directory, exc)


def _retire_instance_containers(
    settings: Any, app: AppDescriptor, out_root: Path
) -> list[RenderedApp]:
    """Take away what a per-instance render left for an app now run by one shared container.

    A leftover index would have the deployer declare those containers beside the
    shared one, so the same sources would be polled twice. Each one named is
    reported for removal, because its container may still be running.
    """
    directory = custom_env_dir(settings)
    index = directory / f"{app.service}{INSTANCE_INDEX_SUFFIX}" if directory else None
    listed: set[str] = set()
    if index is not None and index.is_file():
        listed = {
            line.strip()
            for line in index.read_text(encoding="utf-8", errors="replace").splitlines()
        }
    dropped = _prune_instance_dirs(out_root / app.service, [fs.name for fs in app.files])
    if index is not None and index.is_file():
        _prune_custom_env(settings, app.service, [])
        try:
            index.unlink()
        except OSError as exc:
            _report_unwritable(index.name, index.parent, exc)
    names = sorted(name for name in listed | set(dropped) if name)
    return [
        RenderedApp(
            service=app.service,
            instance=name,
            directory=out_root / app.service / name,
            changed=True,
            restart_required=False,
            per_instance=True,
            removed=True,
            apply_command=apply_command(settings),
        )
        for name in names
    ]


def _listed(settings: Any, service: str) -> set[str]:
    """The instance names the index holds."""
    directory = custom_env_dir(settings)
    index = directory / f"{service}{INSTANCE_INDEX_SUFFIX}" if directory else None
    if index is None or not index.is_file():
        return set()
    return {
        line.strip() for line in index.read_text(encoding="utf-8", errors="replace").splitlines()
    } - {""}


def render(
    gc: GitCrud, settings: Any, into: list[RenderedApp] | None = None, *, prune: bool = True
) -> list[RenderedApp]:
    """Render every app's config from the deploy repo. Returns what was written.

    Safe to call on every write: an app whose rendered content is unchanged is
    reported with ``changed`` false and its file is not touched, so nothing
    restarts because the engine ran again.

    ``into`` is filled as each app is written, so a caller still holds the apps
    written before one that raised.

    ``prune`` False removes nothing an instance missing from this clone left behind, in
    the shared file and the instance index too.
    """
    if not enabled(settings):
        return []
    out_root = _out_root(settings)
    mount_root = _mount_root(settings)
    out_root.mkdir(parents=True, exist_ok=True)
    written: list[RenderedApp] = [] if into is None else into
    failed: list[str] = []
    for app in renderable(settings):
        try:
            _render_app(gc, app, settings, out_root, mount_root, written, prune=prune)
        except (AppConfigError, OSError, *STORED_YAML_ERRORS) as exc:
            logger.warning("app config not rendered", app=app.service, error=str(exc))
            failed.append(app.service)
    if failed:
        raise AppConfigError(f"no config rendered for {', '.join(failed)}")
    return written


def _render_app(
    gc: GitCrud,
    app: AppDescriptor,
    settings: Any,
    out_root: Path,
    mount_root: str,
    written: list[RenderedApp],
    *,
    prune: bool,
) -> None:
    """Render one app into *written*, as :func:`render` does.

    Raises:
        AppConfigError: An instance was not rendered.
    """
    if shares_one_container(app, settings):
        unread: list[str] = []
        merged, not_run = _merged_overlay(gc, app, settings, unread)
        writes = _keep_held(gc, app, settings, merged, unread, prune=prune)
        if writes:
            written.append(_render_one(gc, app, None, settings, out_root, mount_root, doc=merged))
        written.extend(not_run)
        if writes and prune:
            written.extend(_retire_instance_containers(settings, app, out_root))
        if unread:
            raise AppConfigError(f"{app.service}: no config rendered for {', '.join(unread)}")
        if merged and not writes:
            raise AppConfigError(f"{app.service}: the file there runs sources under other settings")
        return
    found = _instances_for(gc, app)
    # This clone has no overlay for the app, so the file already there stands.
    if not prune and found == [None] and (out_root / app.service / app.config_file).is_file():
        return
    failed: list[str] = []
    for instance in found:
        try:
            written.append(_render_one(gc, app, instance, settings, out_root, mount_root))
        except (AppConfigError, OSError, *STORED_YAML_ERRORS) as exc:
            if app.multiplicity is not Multiplicity.PER_CONFIG:
                raise
            logger.warning(
                "instance config not rendered",
                app=app.service,
                instance=instance.instance if instance is not None else "",
                error=str(exc),
            )
            failed.append(instance.instance if instance is not None else app.service)
    if app.multiplicity is Multiplicity.PER_CONFIG:
        _settle_instances(
            settings,
            app,
            [i.instance for i in found if i is not None],
            out_root,
            written,
            prune=prune,
        )
    if failed:
        raise AppConfigError(f"{app.service}: no config rendered for {', '.join(failed)}")


def _settle_instances(
    settings: Any,
    app: AppDescriptor,
    names: list[str],
    out_root: Path,
    written: list[RenderedApp],
    *,
    prune: bool,
) -> None:
    """Index a per-config app's instances, dropping what *prune* says it no longer has."""
    if not prune:
        listed = _listed(settings, app.service)
        write_instance_index(settings, app.service, sorted(listed | set(names)))
        return
    # An app-level render's file-set directories share this parent with the instances.
    dropped = _prune_instance_dirs(out_root / app.service, [*names, *(fs.name for fs in app.files)])
    written.extend(
        RenderedApp(
            service=app.service,
            instance=name,
            directory=out_root / app.service / name,
            changed=True,
            restart_required=False,
            per_instance=True,
            removed=True,
            apply_command=apply_command(settings),
        )
        for name in dropped
    )
    _prune_custom_env(settings, app.service, names)
    write_instance_index(settings, app.service, names)
    _clear_app_level_custom_env(settings, app)


def restart_hints(rendered: list[RenderedApp]) -> list[str]:
    """The command per app whose change the running process cannot take in place."""
    return [r.restart_hint for r in rendered if r.restart_hint]


def render_and_report(
    gc: GitCrud | None,
    settings: Any,
    failures: list[str] | None = None,
    *,
    prune: bool = True,
) -> list[str]:
    """Render, log what changed, and return the restart hints for the API response.

    Never raises: a deployment whose rendered directory is unwritable still has
    a working API and a deploy repo, and the next write renders it again. A
    render that stops part way adds :data:`NOT_RENDERED` to *failures*, and the
    hints cover the apps written before it stopped.
    """
    if gc is None or not enabled(settings):
        return []
    rendered: list[RenderedApp] = []
    try:
        render(gc, settings, into=rendered, prune=prune)
    except Exception as exc:  # the next write renders it again
        logger.warning("app config not rendered for the running containers", error=str(exc))
        if failures is not None:
            failures.append(NOT_RENDERED)
    for entry in rendered:
        if not entry.changed:
            continue
        if entry.not_run:
            logger.warning(
                "An instance is not run: the shared container cannot take its config",
                app=entry.service,
                instance=entry.instance,
                reason=entry.not_run,
            )
            continue
        if entry.removed:
            logger.info(
                "Removed the rendered config of an instance the deploy repo dropped",
                app=entry.service,
                instance=entry.instance,
                container=entry.container,
                restart=entry.restart_hint,
            )
            continue
        logger.info(
            "Rendered an app's config for its running container",
            app=entry.service,
            instance=entry.instance,
            container=entry.container,
            restart=entry.restart_hint or "not needed",
        )
    return restart_hints(rendered)
