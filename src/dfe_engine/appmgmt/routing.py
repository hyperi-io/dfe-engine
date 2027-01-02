#  Project:      dfe-engine
#  File:         appmgmt/routing.py
#  Purpose:      Deliver source-derived routing into an app instance's overlay
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Routing an app cannot be told by hand, because the sources already say it.

A source declares how its data enters: a receiver match rule, or a fetcher
that polls it in. ``services/source_routing.py`` turns every source into the
receiver's ``rules`` and the loader's table map. What was missing is
DELIVERY: the compiled block had no path into the overlay Argo applies, so a
deployed receiver ran on its built-in defaults and every event landed in the
default topic whatever the sources said.

Tenancy is compiled the same way, from a :class:`~dfe_engine.orgs.tenancy.Tenancy`
read once per pass: your org's first tenant id (``unassigned`` with none named) as the
receiver's, loader's and fetcher's default tenant, each fetched source's org into its fetcher, each ingest credential's orgs
into the receiver's ``ingest_bindings``, each bearer listener's ``auth`` from
the credentials that list it, and its ``wec`` listeners from those that sign Windows hosts in.

This module is that path. The compiled block is DERIVED state, so it behaves
like a resolved link rather than an edited value: ``status`` compares what the
sources currently compile to against what the overlay carries, and ``sync``
rewrites the overlay to match. A hand edit is reported as drift instead of being
mistaken for intent.

Two scopes. A STACK-scoped block (receiver, loader, archiver) compiles from every
source into the one deployment. An INSTANCE-scoped block (the fetcher, each
transform) compiles from the single source the instance is named for, so each
deployment carries exactly its own source's stanza.

An app carries one or more NAMED blocks, each owned whole: the receiver's rules
and its destination set are separate sections it reads separately, and a block
the compile stops emitting is removed rather than left beside the new one, which
is how moving a source between transports clears the keys of the one it left.
An operator's own ``routing.dlq`` keys and acknowledgements settings are the
exceptions: a sync keeps them.

Which apps have compiled routing, which compiler they use, its scope and where
each block lands are all declared in the app manifest, so adding one is a
manifest edit. The registry here maps a declared compiler NAME to the function
that implements it - a new app reusing an existing compiler needs no code at all.
"""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.appmgmt.appconfig import ENV_ROOT
from dfe_engine.appmgmt.contract import binding_overrides
from dfe_engine.gitcrud.engine import del_path, get_path, set_path
from dfe_engine.orgs.models import UNASSIGNED_ORG_ID
from dfe_engine.orgs.tenancy import (
    Tenancy,
    UnknownOrgError,
    compile_ingest_bindings,
    default_tenant_id,
    held_bindings,
)
from dfe_engine.source.alignment import require_one_type
from dfe_engine.source.models import Source, SourceTransform
from dfe_engine.source.reader import SourceReader
from dfe_engine.source.registry import SourceNotFoundError, require_equals_route
from dfe_engine.yaml_utils import yaml_parse_scope

from . import catalogue
from .catalogue import AppDescriptor, CatalogueError
from .scaling import DeployTarget

if TYPE_CHECKING:
    from dfe_engine.source.flow import SourceFlow

# The compiled config names the bus mechanism, because that is what the app reads.
BUS_TRANSPORT = "kafka"

# The receiver's switches for answering a sender only once its records are stored.
ACKNOWLEDGEMENTS_BLOCKS = {
    "server_acknowledgements": "server.acknowledgements.enabled",
    "otlp_acknowledgements": "otlp.acknowledgements.enabled",
}

# The loader's per-table _json/_raw capture, compiled from the derived schemas.
CAPTURE_BLOCK = "capture"

# A receiver listener's auth block is its config section's name with this after it.
AUTH_BLOCK_SUFFIX = "_auth"


class UnknownRoutingCompilerError(KeyError):
    """Raised when the manifest names a compiler this engine does not implement."""


class RoutingNotCompiledError(ValueError):
    """Raised when an app's routing is not derived from the sources."""


class RoutingNotApplicableError(ValueError):
    """Raised when an instance-scoped compiler has no source to compile from.

    The instance names a source that does not exist, or one whose origin is not
    this app's: a fetcher instance for a receiver-based source has nothing to run.
    """


class OrgUnreadableError(RoutingNotApplicableError):
    """The source's org file does not load, so what is rendered for it stands."""


class TenancyNotGivenError(TypeError):
    """A compiler that writes tenancy was called with no tenancy to compile from.

    Not a :class:`RoutingNotApplicableError`, which removes an instance: a caller
    that forgot the tenancy must fail, never compile the bindings away.
    """


@dataclass(frozen=True, slots=True)
class RoutingStatus:
    """What the sources compile to now, against what the overlay carries."""

    compiler: str
    values_paths: dict[str, str]
    compiled: dict[str, Any]
    """Each derived block a sync would write now, by name."""

    deployed: dict[str, Any]
    """The same blocks as the overlay carries them. A block it lacks is absent here."""

    overrides: tuple[str, ...] = ()
    """Each key of the overlay covering the compiled bindings."""

    @property
    def drift(self) -> bool:
        """Whether a sync would change the overlay."""
        return self.compiled != self.deployed or bool(self.overrides)

    @property
    def absent(self) -> bool:
        """Whether the overlay carries no routing at all.

        Worth separating from drift: an absent block means the app is running on
        its built-in defaults, which is how a receiver silently ignores every
        source rule ever defined.
        """
        return not self.deployed


def reaches_apps(target: DeployTarget, *, writes_app_config: bool) -> bool:
    """Whether an overlay written here reaches the app that reads it.

    A fact about the DEPLOYMENT rather than a test of its target, because two
    different mechanisms deliver the same overlay. On Kubernetes the GitOps
    controller applies it and the pod rolls onto it. On Compose there is no
    chart, so ``appconfig`` renders each app's own config file into a directory
    the containers mount - and a Compose deployment that wires neither still
    reports false, since its running receiver would keep the routing it started
    with.

    Args:
        target: Where this deployment runs.
        writes_app_config: Whether the engine itself renders the apps' config
            files here, which is ``appconfig.enabled``.
    """
    if target is DeployTarget.DOCKER:
        return writes_app_config
    return True


def _bound_source(registry: SourceReader, instance: str | None) -> Source:
    """The source an instance-scoped block compiles from."""
    if not instance:
        raise RoutingNotApplicableError("an instance-scoped app is named for its source")
    try:
        return registry.get_source(instance)
    except SourceNotFoundError as exc:
        raise RoutingNotApplicableError(f"no source {instance!r} is defined") from exc


def _flow(source: Source, settings: Any) -> SourceFlow:
    """This source's resolved stages, or why it has none to compile.

    The resolver holds every transport and endpoint rule, so a compiler asks it
    rather than restating any of them. A source that cannot run is refused at
    save, so reaching a FlowError here means the deployment moved underneath a
    stored source - reported, never compiled around.
    """
    # Imported here because the resolver reaches back into this package for the
    # catalogue: at module level the two would deadlock on whichever loads first.
    from dfe_engine.source.flow import FlowError, resolve_flow

    try:
        return resolve_flow(source, settings)
    except FlowError as exc:
        raise RoutingNotApplicableError(str(exc)) from exc


def into_blocks(app: AppDescriptor, values: dict[str, object]) -> dict[str, Any]:
    """Group compiled dot-path values into the named blocks the manifest declares."""
    blocks: dict[str, Any] = {}
    for path, value in values.items():
        name, inner = app.block_for(path)
        if not inner:
            blocks[name] = value
        else:
            set_path(blocks.setdefault(name, {}), inner, value)
    return blocks


def _required(tenancy: Tenancy | None, app: AppDescriptor) -> Tenancy:
    """The tenancy a compiler needs, or the error a caller that passed none gets."""
    if tenancy is None:
        raise TenancyNotGivenError(f"{app.service}'s routing compiles tenancy, and none was given")
    return tenancy


def _add_relay_settings(app: AppDescriptor, blocks: dict[str, Any], settings: Any) -> None:
    """Add what dfe-receiver needs set before it starts with a relay credential.

    That is dead letters synced to disk, and a sender answered once its records are
    stored, over HTTP and OTLP. A key the deployment's own Compose config sets is left
    out, because the overlay would cover it.
    """
    # At call time: appconfig reads this module.
    from . import appconfig

    try:
        base = appconfig.base_config(settings, app.service) if appconfig.enabled(settings) else {}
    except appconfig.AppConfigError as exc:
        logger.error(
            "the deployment's own config cannot be read, so the relay settings are left out",
            app=app.service,
            error=str(exc),
        )
        return
    if get_path(base, "routing.dlq.file_durable") is None:
        set_path(blocks, "routing.dlq.file_durable", True)
    for block, setting in ACKNOWLEDGEMENTS_BLOCKS.items():
        if get_path(base, setting) is not None:
            continue
        if block not in app.routing_paths:
            logger.error(
                f"{app.service}: this manifest declares no {block} overlay path, "
                f"so {setting} is left out"
            )
            continue
        blocks[block] = True


def _receiver(
    app: AppDescriptor,
    registry: SourceReader,
    settings: Any,
    instance: str | None,
    tenancy: Tenancy | None,
) -> dict[str, Any]:
    from dfe_engine.orgs.ingest_credentials import LISTENER_SECTIONS
    from dfe_engine.orgs.ingest_tokens import compile_listener_auth
    from dfe_engine.orgs.wec import compile_wec
    from dfe_engine.services.source_routing import (
        compile_receiver_destinations,
        compile_receiver_routing,
        compile_receiver_rules,
    )

    tenancy = _required(tenancy, app)
    # Only the keys the engine derives: the block is written whole, so a model
    # default in it would overwrite the deployment's own setting for that key.
    routing = compile_receiver_routing(
        registry, source_org_id=settings.ingest.source_org_id, tenancy=tenancy
    )
    destinations = compile_receiver_destinations(registry, settings)
    blocks: dict[str, Any] = {
        "routing": routing.model_dump(mode="json", exclude_unset=True),
        "rules": compile_receiver_rules(registry).model_dump(mode="json", exclude_defaults=True),
        "ingest_bindings": compile_ingest_bindings(tenancy),
        "destinations": destinations.model_dump(mode="json", exclude_unset=True),
    }
    for listener, auth in compile_listener_auth(tenancy, settings.secrets).items():
        blocks[f"{LISTENER_SECTIONS[listener]}{AUTH_BLOCK_SUFFIX}"] = auth
    if tenancy.takes_relays:
        _add_relay_settings(app, blocks, settings)
    # Absent while no credential signs Windows hosts in, so the listeners stay off.
    windows = compile_wec(
        tenancy.credentials,
        settings.ingest.wec,
        bus=settings.transport.bus_present,
        deployment=settings.deployment.namespace,
    )
    if undeclared := sorted(set(windows) - set(app.routing_paths)):
        logger.error(
            f"{app.service}: this manifest declares no {', '.join(undeclared)} overlay path, "
            "so the Windows event listeners are left out"
        )
        return blocks
    blocks.update(windows)
    return blocks


def _loader(
    app: AppDescriptor,
    registry: SourceReader,
    settings: Any,
    instance: str | None,
    tenancy: Tenancy | None,
) -> dict[str, Any]:
    from dfe_engine.schema.derived_registry import derived_reference_root
    from dfe_engine.schema.schema_builder_v2 import inherited_builder_kwargs
    from dfe_engine.services.source_routing import compile_loader_capture, compile_loader_routing

    db = settings.clickhouse.effective_data_database
    # Every source on one meta schema reads the same file, so it is parsed once per compile.
    with yaml_parse_scope():
        # Only the keys the sources derive: the block is written whole, so a model
        # default in it would overwrite the deployment's own setting for that key.
        compiled = compile_loader_routing(
            registry,
            db=db,
            tenancy=tenancy,
            derived_base_dir=derived_reference_root(settings),
            schemas_base_dir=settings.schemas.schemas_dir or None,
            builder_kwargs=inherited_builder_kwargs(settings),
        )
        capture = compile_loader_capture(
            registry,
            db=db,
            derived_base_dir=derived_reference_root(settings),
            schemas_base_dir=settings.schemas.schemas_dir or None,
        )
    blocks: dict[str, Any] = {"routing": compiled.model_dump(mode="json", exclude_unset=True)}
    if capture and CAPTURE_BLOCK not in app.routing_paths:
        logger.warning(
            f"{app.service}: {len(capture)} source(s) turn a catch-all column off, and this "
            f"manifest declares no {CAPTURE_BLOCK!r} overlay path - the loader will keep "
            f"populating _json and _raw for them"
        )
        return blocks
    # Absent when no derived schema turns a catch-all off, so the overlay path is
    # removed rather than pinned to an empty map.
    if capture:
        blocks[CAPTURE_BLOCK] = capture
    return blocks


def _archiver(
    app: AppDescriptor,
    registry: SourceReader,
    settings: Any,
    instance: str | None,
    tenancy: Tenancy | None,
) -> dict[str, Any]:
    from dfe_engine.services.source_routing import compile_archiver_topics

    return {"topics": compile_archiver_topics(registry, settings)}


def _fetcher_route(
    flow: SourceFlow, route: Any, registry: SourceReader, settings: Any
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """One route: which fetched records go to ANOTHER source's landing, and where.

    The target has to exist and be live, because a route to a source with no
    table sends records nowhere. And it has to be on the same transport, because
    a fetcher delivers over one.

    Returns the destination's name, the transport block the fetcher builds a
    sender from, and the rule naming it. The fetcher reaches a route target
    through ``output.destinations`` and matches on the name (``config/mod.rs``
    ``OutputRoute``), so a rule carrying the address itself is refused at load.

    Raises:
        SourceValidationError: The route compares with anything but ``equals``.
        RoutingNotApplicableError: The target is missing, not active, or on the
            other transport.
    """
    # A route stored before the save path refused this one still reaches here.
    require_equals_route(flow.source, route)
    try:
        target = registry.get_source(route.source)
    except SourceNotFoundError as exc:
        raise RoutingNotApplicableError(
            f"source {flow.source!r} routes to {route.source!r}, which is not defined"
        ) from exc
    if target.state != "active":
        raise RoutingNotApplicableError(
            f"source {flow.source!r} routes to {route.source!r}, which is {target.state}"
        )
    target_flow = _flow(target, settings)
    if target_flow.transport != flow.transport:
        raise RoutingNotApplicableError(
            f"source {flow.source!r} routes to {route.source!r}, which is on the other "
            "transport; a fetcher delivers over one"
        )
    spec: dict[str, Any] = {BUS_TRANSPORT: {"topic": target.landing_label()}}
    rule = {
        "match_field": route.match.field,
        "match_value": route.match.value,
        "destination": route.source,
    }
    return route.source, spec, rule


def _fetched_tenant(source: Source, tenancy: Tenancy | None, app: AppDescriptor) -> str:
    """The ``_org_id`` a fetched source's records carry: its org's first tenant id.

    A source naming no org takes the tenant every record naming none takes.

    Raises:
        RoutingNotApplicableError: The source names an org that is not registered,
            so the fetcher is not run rather than stamping another org's tenant.
    """
    org = source.fetcher.org if source.fetcher is not None else None
    if org is None:
        return default_tenant_id(tenancy)
    tenancy = _required(tenancy, app)
    if org in tenancy.unreadable:
        raise OrgUnreadableError(
            f"source {source.source!r} belongs to org {org!r}, whose file does not load"
        )
    try:
        return tenancy.tenant_id(org)
    except UnknownOrgError as exc:
        raise RoutingNotApplicableError(
            f"source {source.source!r} belongs to org {org!r}, which is not registered"
        ) from exc


def _fetcher(
    app: AppDescriptor,
    registry: SourceReader,
    settings: Any,
    instance: str | None,
    tenancy: Tenancy | None,
) -> dict[str, Any]:
    """What this fetcher instance polls, where the records it pulls are sent, and their org.

    A source is one connector type, so the composed block carries one. A stored
    source that spans two is refused here rather than deployed, which is the
    second place the rule holds (the first is the save path).

    A family the manifest declares keyed is a map of instances, so the stanza
    sits under the source's name there rather than on the family itself.
    """
    source = _bound_source(registry, instance)
    fetcher = source.fetcher
    if fetcher is None:
        raise RoutingNotApplicableError(f"source {instance!r} is receiver-based, not fetched")
    flow = _flow(source, settings)
    org_id = _fetched_tenant(source, tenancy, app)

    stanza: dict[str, Any] = {
        "enabled": True,
        # The bare landing label: the fetcher appends its own topic suffix.
        "topic": fetcher.landing_label(source.source),
    }
    stanza.update(fetcher.config)
    if fetcher.source_type in app.keyed_source_types:
        # One source is one topic and one table, and the engine creates only the landing topic and table.
        stanza["topic_per_dump_unit"] = False
    # Checked on the flat stanza, the same shape the save path checks.
    require_one_type(source.source, {fetcher.source_type: stanza}, settings)
    polls: dict[str, Any] = {fetcher.source_type: stanza}
    if fetcher.source_type in app.keyed_source_types:
        # The instance id keys the fetcher's cursor store, so it is the source's stable name.
        polls = {fetcher.source_type: {source.source: stanza}}

    output: dict[str, Any] = {"type": BUS_TRANSPORT}
    destinations: dict[str, Any] = {}
    rules: list[dict[str, Any]] = []
    for route in fetcher.routes:
        name, spec, rule = _fetcher_route(flow, route, registry, settings)
        destinations[name] = spec
        rules.append(rule)
    if rules:
        output["destinations"] = destinations
        output["routes"] = rules

    return {
        "sources": polls,
        "output": output,
        "org_id": org_id,
        "default_org_id": default_tenant_id(tenancy),
    }


def _transform(
    app: AppDescriptor,
    registry: SourceReader,
    settings: Any,
    instance: str | None,
    tenancy: Tenancy | None,
) -> dict[str, Any]:
    """One transform instance's input and output, for the source it is named for.

    The manifest's ``source_binding`` ties the instance to its source, because
    each transform names its topics, consumer group and output key differently.
    """
    source = _bound_source(registry, instance)
    flow = _flow(source, settings)
    if flow.transform is None:
        raise RoutingNotApplicableError(f"source {instance!r} has no transform stage")
    if flow.transform.app is None:
        raise RoutingNotApplicableError(
            f"source {instance!r} is transformed by the customer's own pipeline, "
            "which the engine does not deploy"
        )
    if flow.transform.app != app.service:
        raise RoutingNotApplicableError(
            f"source {instance!r} is transformed by {flow.transform.app}, not {app.service}"
        )

    blocks = into_blocks(app, catalogue.render_source_binding(app, source.source))
    if app.variant_path and flow.transform.variant:
        name, inner = app.block_for(app.variant_path)
        set_path(blocks.setdefault(name, {}), inner, flow.transform.variant)
    _write_detection(app, blocks, source.transform)
    _write_conf(app, blocks, source.transform)
    return blocks


def _write_detection(
    app: AppDescriptor, blocks: dict[str, Any], transform: SourceTransform | None
) -> None:
    """Write the source's mode and detect settings where the app names them.

    Only what the source states reaches the overlay, so an app that detects nothing
    and a source that sets nothing both leave the blocks as they were. The source
    model has already refused a mode or detect for an app declaring no path.
    """
    if transform is None:
        return
    if transform.mode is not None and app.mode_path:
        name, inner = app.block_for(app.mode_path)
        set_path(blocks.setdefault(name, {}), inner, transform.mode)
    if transform.detect is not None and app.detect_path:
        name, inner = app.block_for(app.detect_path)
        detect = transform.detect.model_dump(mode="json", exclude_defaults=True)
        set_path(blocks.setdefault(name, {}), inner, detect)


def _write_conf(
    app: AppDescriptor, blocks: dict[str, Any], transform: SourceTransform | None
) -> None:
    """Write the source's ``conf`` where the app names it, when there is any to write."""
    if transform is None or not transform.conf or not app.conf_path:
        return
    name, inner = app.block_for(app.conf_path)
    set_path(blocks.setdefault(name, {}), inner, copy.deepcopy(transform.conf))


Compiler = Callable[[AppDescriptor, SourceReader, Any, str | None, Tenancy | None], dict[str, Any]]

# Named because callers outside the compile path select a stage by them.
LOADER_COMPILER = "loader"
TRANSFORM_COMPILER = "transform"

_COMPILERS: dict[str, Compiler] = {
    "receiver": _receiver,
    LOADER_COMPILER: _loader,
    "archiver": _archiver,
    "fetcher": _fetcher,
    TRANSFORM_COMPILER: _transform,
}


def compilers() -> list[str]:
    """Every compiler name the manifest may declare."""
    return sorted(_COMPILERS)


def compile_for(
    app: AppDescriptor,
    registry: SourceReader,
    settings: Any,
    *,
    instance: str | None = None,
    tenancy: Tenancy | None = None,
) -> dict[str, Any]:
    """What this app's routing block should be, given the current sources and tenancy.

    ``instance`` is the bound source for an instance-scoped app and ignored by a
    stack-scoped one. ``tenancy`` is required where the app's compiler writes it:
    the receiver's always, a fetcher's when its source names an org.

    Raises:
        TenancyNotGivenError: The compiler needs ``tenancy`` and none was given.
    """
    if not app.has_compiled_routing:
        raise RoutingNotCompiledError(
            f"{app.service} declares no routing compiler; its routing is not "
            "derived from the source definitions"
        )
    try:
        compiler = _COMPILERS[app.routing_compiler]
    except KeyError:
        raise UnknownRoutingCompilerError(app.routing_compiler) from None
    bound = instance if app.routing_is_per_instance else None
    blocks = compiler(app, registry, settings, bound, tenancy)
    undeclared = set(blocks) - set(app.routing_paths)
    if undeclared:
        raise CatalogueError(
            f"{app.service}: compiler {app.routing_compiler!r} emitted "
            f"{', '.join(sorted(undeclared))}, which the manifest gives no overlay path"
        )
    return blocks


def status(
    app: AppDescriptor,
    doc: dict,
    registry: SourceReader,
    settings: Any,
    *,
    instance: str | None = None,
    tenancy: Tenancy | None = None,
) -> RoutingStatus:
    """Compare the compiled routing against what the overlay carries."""
    compiled = compile_for(app, registry, settings, instance=instance, tenancy=tenancy)
    return compare(app, doc, compiled)


def _keep_own(app: AppDescriptor, doc: dict, compiled: dict[str, Any]) -> dict[str, Any]:
    """*compiled*, with what the overlay keeps of its own in it.

    That is the ``routing.dlq`` keys, the acknowledgements settings, and the entry of
    each external topic or credential the compile can't state.
    """
    if "external_topics" in compiled.get("routing", {}):
        compiled = {**compiled, "routing": _keep_topics(app, doc, compiled["routing"])}
    kept = dict(compiled)
    if isinstance(bindings := compiled.get("ingest_bindings"), dict):
        path = f"{app.routing_paths['ingest_bindings']}.credentials"
        credentials = held_bindings(bindings["credentials"], get_path(doc, path, default=None))
        kept["ingest_bindings"] = {**bindings, "credentials": credentials}
        # A host whose events no org could read is refused, so it keeps them.
        unread = {
            name
            for name, entry in bindings["credentials"].items()
            if "may_hold" in entry and credentials[name].get("orgs") != [UNASSIGNED_ORG_ID]
        }
        if unread:
            _keep_windows(app, doc, kept, unread)
    if "routing" in compiled:
        own = get_path(doc, f"{app.routing_paths['routing']}.dlq")
        stated = {k: v for k, v in own.items() if v is not None} if isinstance(own, dict) else {}
        if stated:
            routing = compiled["routing"]
            kept["routing"] = {**routing, "dlq": {**routing.get("dlq", {}), **stated}}
    for block in ACKNOWLEDGEMENTS_BLOCKS.keys() & compiled.keys():
        own = get_path(doc, app.routing_paths[block])
        if own is not None:
            kept[block] = own
    return kept


def _keep_windows(app: AppDescriptor, doc: dict, kept: dict[str, Any], unread: set[str]) -> None:
    """Keep in *kept* the Windows identities *doc* holds for the *unread* credentials."""

    def stored(name: str) -> Any:
        path = app.routing_paths.get(name)
        return get_path(doc, path, default=None) if path else None

    held = stored("wec_listeners")
    listeners = copy.deepcopy(kept.get("wec_listeners", []))
    found = False
    for listener in held if isinstance(held, list) else []:
        identities = listener.get("identities") if isinstance(listener, dict) else None
        mine = [
            row
            for row in (identities if isinstance(identities, list) else [])
            if isinstance(row, dict) and str(row.get("credential")) in unread
        ]
        if not mine:
            continue
        found = True
        bound = listener.get("bind_address")
        same = next((each for each in listeners if each.get("bind_address") == bound), None)
        if same is None:
            listeners.append({**listener, "identities": mine})
        else:
            rows = [*same["identities"], *mine]
            same["identities"] = sorted(rows, key=lambda row: str(row["credential"]))
    if not found:
        return
    kept["wec_listeners"] = listeners
    for name in ("wec_enabled", "wec_store", "wec_deployment"):
        if name not in kept and (value := stored(name)) is not None:
            kept[name] = copy.deepcopy(value)


def _keep_topics(app: AppDescriptor, doc: dict, routing: dict[str, Any]) -> dict[str, Any]:
    """*routing*, with the overlay's own entry for each external topic carrying no tenant id."""
    stored = get_path(doc, f"{app.routing_paths['routing']}.external_topics", default=None)
    held = {
        entry.get("source"): entry
        for entry in _mappings(stored)
        if all(isinstance(entry.get(key), str) and entry[key] for key in ("source", "org_id"))
    }
    topics = [
        held.get(entry.get("source")) if entry.get("org_id") == "" else entry
        for entry in _mappings(routing["external_topics"])
    ]
    kept = {**routing, "external_topics": [entry for entry in topics if entry]}
    if not kept["external_topics"]:
        del kept["external_topics"]
    return kept


def _mappings(value: Any) -> list[dict[str, Any]]:
    """The mappings in *value*, none where it is no list."""
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def compare(app: AppDescriptor, doc: dict, compiled: dict[str, Any]) -> RoutingStatus:
    """Compare routing :func:`compile_for` already returned against what the overlay carries."""
    compiled = _keep_own(app, doc, compiled)
    deployed: dict[str, Any] = {}
    for name, path in app.routing_paths.items():
        found = get_path(doc, path, default=None)
        # With nothing compiled, an acknowledgements value is the operator's.
        if name in ACKNOWLEDGEMENTS_BLOCKS and name not in compiled:
            continue
        if found is not None:
            deployed[name] = found
    return RoutingStatus(
        compiler=app.routing_compiler,
        values_paths=dict(app.routing_paths),
        compiled=compiled,
        deployed=deployed,
        overrides=tuple(binding_overrides(doc, app.service))
        if "ingest_bindings" in compiled
        else (),
    )


def apply(app: AppDescriptor, doc: dict, compiled: dict[str, Any]) -> None:
    """Write the compiled blocks into the overlay. Mutates ``doc``.

    The one writer of derived state: a block the compile no longer emits is
    removed, so nothing survives a source moving between transports. The overlay's own
    ``routing.dlq`` keys and acknowledgements settings stay.
    """
    compiled = _keep_own(app, doc, compiled)
    for name, path in app.routing_paths.items():
        if name in compiled:
            set_path(doc, path, compiled[name])
        elif name not in ACKNOWLEDGEMENTS_BLOCKS:
            del_path(doc, path)
    if "ingest_bindings" in compiled:
        _drop_overrides(app, doc)


def _drop_overrides(app: AppDescriptor, doc: dict) -> None:
    """Take each hand override of the bindings out of *doc*, so the compiled ones apply."""
    dropped = tuple(binding_overrides(doc, app.service))
    if not dropped:
        return
    for key in dropped:
        root, _, rest = key.partition(".")
        if root == ENV_ROOT:
            doc[root] = {name: v for name, v in doc[root].items() if str(name) != rest}
        else:
            del_path(doc, key)
    logger.warning(
        "Dropping a hand override of the derived ingest bindings", app=app.service, keys=dropped
    )


def sync(
    app: AppDescriptor,
    doc: dict,
    registry: SourceReader,
    settings: Any,
    *,
    instance: str | None = None,
    tenancy: Tenancy | None = None,
) -> bool:
    """Bring the overlay into step with the sources and tenancy. Mutates ``doc``.

    Returns whether anything changed, so an unchanged sync is not a commit.
    """
    compiled = compile_for(app, registry, settings, instance=instance, tenancy=tenancy)
    return sync_compiled(app, doc, compiled)


_FED_BY_SOURCES = ("routing", "rules", "destinations")
"""The blocks of an app holding ingest bindings that the sources feed."""


def without_dropping(app: AppDescriptor, doc: dict, compiled: dict[str, Any]) -> dict[str, Any]:
    """*compiled*, made safe to write while a source can't be read.

    Each app gains and updates routes but loses none.
    """
    receiver = "ingest_bindings" in compiled
    kept = dict(compiled)
    for name, path in app.routing_paths.items():
        stored = get_path(doc, path, default=None)
        if stored is None or (receiver and name not in _FED_BY_SOURCES):
            continue
        kept[name] = _union(stored, compiled.get(name))
    # The source that can't be read may be the one the default is compiled from.
    default = get_path(doc, f"{app.routing_paths['destinations']}.default") if receiver else None
    if default is not None:
        set_path(kept, "destinations.default", default)
    return kept


def _union(stored: Any, compiled: Any) -> Any:
    """*compiled*, with every key and list entry only *stored* holds.

    Each such entry follows the one it follows in *stored*, because the first rule to match wins.
    """
    if compiled is None:
        return copy.deepcopy(stored)
    if isinstance(stored, dict) and isinstance(compiled, dict):
        return stored | {key: _union(stored.get(key), value) for key, value in compiled.items()}
    if isinstance(stored, list) and isinstance(compiled, list):
        merged = list(compiled)
        named = [_entry_name(entry) for entry in compiled]
        at = 0
        for entry in stored:
            name = _entry_name(entry)
            if name in named:
                at = named.index(name) + 1
                continue
            merged.insert(at, entry)
            named.insert(at, name)
            at += 1
        return merged
    return compiled


def _entry_name(entry: Any) -> Any:
    """What makes a list entry the same one: its source or its rule id, or else itself."""
    return entry.get("source", entry.get("id", entry)) if isinstance(entry, dict) else entry


def sync_compiled(app: AppDescriptor, doc: dict, compiled: dict[str, Any]) -> bool:
    """:func:`sync` with routing :func:`compile_for` already returned. Mutates ``doc``."""
    if not compare(app, doc, compiled).drift:
        return False
    apply(app, doc, compiled)
    return True
