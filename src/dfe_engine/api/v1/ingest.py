#  Project:      dfe-engine
#  File:         api/v1/ingest.py
#  Purpose:      The receiver's ingest rules: block order and compatibility profiles
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The ingest rule set's order and compatibility profiles, and the receiver's listeners.

GET  /api/v1/ingest/rules                       -> every rule block, in the order it runs
POST /api/v1/ingest/rules/order                 -> reorder one field's blocks
GET  /api/v1/ingest/compat                      -> the deployment's profile bindings
PUT  /api/v1/ingest/compat                      -> apply them
GET  /api/v1/ingest/compat-profiles             -> list the stored profiles
GET  /api/v1/ingest/compat-profiles/{profile}   -> get one
GET  /api/v1/ingest/listeners                   -> which listeners need a token
POST /api/v1/ingest/listeners/{listener}/close  -> make one need a token
POST /api/v1/ingest/listeners/{listener}/open   -> open a closed one

The receiver's rules are compiled from the sources and the profiles they bind,
one block per source and per bound profile, in the order the deployment stores.
A reorder sends the whole list of one field's blocks with the ``If-Match`` the
list was read with. A list naming other blocks than the ones there now answers
409 with the current list, a pinned block 422, and a stale ``If-Match`` 412.
Both writes take ``dry_run`` and end by bringing the apps into step, and
``reload`` says whether the change reached them without a restart.

Reads need ``source:read`` at system scope or in one of the caller's orgs, writes
``source:write``. The rule blocks of a fetcher source bound to an org the caller does
not hold are left out of the list. The bindings and profiles are the deployment's
own and shared by every source, so any reader sees them.

A listener needs a bearer token once it is closed here, and stays that way until it
is opened here. Only a caller at system scope closes one, so an org's admin adds an
ingest credential to a listener after that. Reads need ``org:read``, and ``close``
and ``open`` need ``org:ingest_credentials:write``, all at system scope, because a
listener is the whole deployment's.
"""

import functools
from contextlib import nullcontext
from dataclasses import replace
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from scalo.api import (
    DryRun,
    FieldError,
    ListParams,
    Page,
    PreconditionHeaders,
    ProblemError,
    paginate,
)
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    SourceReg,
    get_interactive_clickhouse_client,
    held_org_names,
    require_action,
    require_ingest_listeners_reauth,
    require_own_org_action,
)
from dfe_engine.api.errors import (
    CHANGE_UNCONFIRMED_WHY,
    ErrorCode,
    hide_backend_text,
    listener_list_failure,
)
from dfe_engine.api.middleware.access_log import route_template
from dfe_engine.api.review import ReviewFields, apply_routing_headers, review_fields
from dfe_engine.api.v1.ingest_credentials import unreadable_listeners
from dfe_engine.api.v1.orgs import reconcile_tenancy
from dfe_engine.api.v1.sources import (
    AppsSync,
    held_source_orgs,
    reconcile_derived_apps,
    source_model_is_readable,
)
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.appmgmt import appconfig, catalogue, instances
from dfe_engine.appmgmt.operations import OperationalReader
from dfe_engine.appmgmt.routing import AUTH_BLOCK_SUFFIX
from dfe_engine.appmgmt.scaling import DeployTarget
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud import ConcurrencyConflictError
from dfe_engine.gitcrud.engine import UnreadableResourceError, get_path
from dfe_engine.gitops.repo import (
    GitopsRefusedError,
    GitopsRemoteError,
    GitopsUnavailableError,
)
from dfe_engine.ingest.models import (
    CompatCover,
    CompatProfile,
    CompatSetting,
    HeaderField,
    IngestRules,
)
from dfe_engine.ingest.store import (
    CompatProfileNotFoundError,
    IngestStore,
    compat_etag,
    order_etag,
    profile_etag,
)
from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    LISTENER_SECTIONS,
    IngestCredential,
    IngestListener,
)
from dfe_engine.orgs.ingest_tokens import (
    compile_listener_auth,
    listeners_needing_token,
    listing_credentials,
    unreadable_orgs_listing,
)
from dfe_engine.orgs.registry import UnreadableOrgError
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.orgs.token_listeners import (
    ListNotReadError,
    ListWriteRefusedError,
    UnreadableListenersError,
)
from dfe_engine.services.source_routing import (
    BlockKind,
    CompiledRules,
    RuleBlock,
    compile_ingest_rules,
    effective_bindings,
)
from dfe_engine.source.models import CompatBinding
from dfe_engine.source.registry import (
    RuleProblem,
    binding_problems,
    bound_versions,
    rule_id_problems,
    version_problems,
)

router = APIRouter(prefix="/ingest", tags=["Ingest rules"], dependencies=[WRITE_TURN])

_READ = Depends(require_own_org_action(scopes_dict["source_read"]))
_WRITE = Depends(require_action(scopes_dict["source_write"]))

RuleTarget = Literal["_source", "_org_id"]

_REFUSED: dict[int | str, dict[str, Any]] = {
    422: {
        "description": (
            "Refused, nothing written: a block named twice or a pinned block (code "
            "invalid_order), or a binding the receiver could not compile (code invalid_binding)"
        ),
    },
    503: {
        "description": (
            "No deploy repo, where the ingest rules live (code not_configured), or other "
            "writes kept moving it, so send this one again (code deploy_repo_busy)"
        )
    },
}


# -- Models ------------------------------------------------------------------


class RuleBlockResponse(BaseModel):
    """One block of the receiver's rule set: a source's rows, a profile's, or the default."""

    id: str = Field(description="source.<name>, compat.<profile> or default")
    target: RuleTarget = Field(description="The header field the block's rows set")
    position: int = Field(description="Where it runs among the field's blocks, from 1")
    kind: BlockKind = Field(description="source, profile, or the receiver's own default")
    name: str = Field(description="The source's name or the profile's id, empty for the default")
    version: str | None = Field(default=None, description="The profile version compiled")
    pinned: bool = Field(description="Runs last whatever the order says, and refuses a move")
    compiled: bool = Field(
        description="Whether its rows are in the receiver's rule set. False where they do not compile"
    )
    rules: list[dict[str, Any]] = Field(
        description="The rows as the receiver reads them, in the order they fire. Empty for the default"
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="What is wrong with it: a row that does not compile, or one an earlier row shadows",
    )


class RuleOrderRequest(BaseModel):
    """One field's blocks, every one of them, in the order they are to run."""

    model_config = ConfigDict(extra="forbid")

    target: RuleTarget = Field(description="The header field whose blocks are reordered")
    blocks: list[str] = Field(
        description="Every block id GET /ingest/rules lists for target bar the pinned default"
    )


class _AppsFields(ReviewFields):
    dry_run: bool = Field(description="Nothing was written: this is what the write would do")
    reload: Literal["hot", "restart"] = Field(
        description=(
            "hot where every app took the change where it stands, restart where "
            "restart_required names a command"
        )
    )
    apps_synced: list[str] = Field(
        default_factory=list, description="Deploy-repo writes made so the apps follow the change"
    )
    apps_sync_error: str | None = Field(
        default=None, description="Why the apps were not brought into step, if not"
    )
    restart_required: list[str] = Field(
        default_factory=list, description="One command per app that cannot take the change in place"
    )


class RuleOrderResponse(_AppsFields):
    """The field's blocks as the reorder leaves them."""

    target: RuleTarget
    blocks: list[RuleBlockResponse]


class CompatResponse(BaseModel):
    """The profiles every source binds unless it names its own list."""

    profiles: list[CompatBinding] = Field(description="The deployment's default bindings")


class CompatWriteResponse(CompatResponse, _AppsFields):
    """The bindings an apply leaves, and what the apps did with them."""


class CompatProfileSummary(BaseModel):
    """A stored profile at its current version, as a list shows it."""

    id: str
    resource_type: Literal["core", "custom"]
    current: str = Field(description="The version a binding takes when it names none")
    versions: list[str] = Field(description="Every published version")
    title: str
    description: str = Field(description="What it reads and what it sets")
    covers: list[CompatCover] = Field(description="The senders it reads")
    targets: list[HeaderField] = Field(description="The header fields its rows set")
    opt_in: list[str] = Field(description="Rows left out until a binding opts in to them")


# -- Helpers -----------------------------------------------------------------


def _store(registry: Any) -> IngestStore:
    """Raises: ProblemError: 503 ``not_configured`` without a deploy repo."""
    store = registry.ingest_store
    if store is None:
        raise ProblemError(
            503,
            "The ingest rules live in the deploy repo, and gitops is not enabled",
            code="not_configured",
        )
    return store


def _compiled(registry: Any, ingest: IngestRules) -> CompiledRules:
    return compile_ingest_rules(registry.get_all_sources(states=("active",)), ingest)


def _block(block: RuleBlock, position: int, compiled: CompiledRules) -> RuleBlockResponse:
    return RuleBlockResponse.model_validate(
        {
            "id": block.id,
            "target": block.target,
            "position": position,
            "kind": block.kind,
            "name": block.name,
            "version": block.version,
            "pinned": block.pinned,
            "compiled": block.id not in compiled.dropped,
            "rules": [
                rule.model_dump(mode="json", by_alias=True, exclude_defaults=True)
                for rule in block.rules
            ],
            "warnings": list(compiled.warnings.get(block.id, ())),
        }
    )


def _blocks(compiled: CompiledRules, target: str) -> list[RuleBlockResponse]:
    return [
        _block(block, position, compiled)
        for position, block in enumerate(compiled.blocks[target], start=1)
    ]


def _movable(compiled: CompiledRules, target: str) -> list[str]:
    return [block.id for block in compiled.blocks[target] if not block.pinned]


def _apps_fields(apps: AppsSync | None, *, dry_run: bool) -> dict[str, Any]:
    synced = apps or AppsSync(changes=[])
    return {
        "dry_run": dry_run,
        "reload": "restart" if synced.restart_required else "hot",
        "apps_synced": synced.changes,
        "apps_sync_error": synced.error,
        "restart_required": synced.restart_required,
    }


def _refuse(code: str, message: str, problems: list[RuleProblem]) -> ProblemError:
    return ProblemError(
        422,
        message,
        code=code,
        errors=[
            FieldError(field=problem.field, location="body", detail=problem.detail, code=code)
            for problem in problems
        ],
    )


def _readable_blocks(
    request: Request, user: CurrentUser, registry: SourceReg, blocks: list[RuleBlockResponse]
) -> list[RuleBlockResponse]:
    """The blocks ``user`` may read: a source's block only where the caller may read the source."""
    held = held_source_orgs(request, user)
    if held is None:
        return blocks
    readable = {
        source.source
        for source in registry.get_all_sources()
        if source_model_is_readable(source, held)
    }
    return [block for block in blocks if block.kind != "source" or block.name in readable]


@router.get("/rules", response_model=Page[RuleBlockResponse], dependencies=[_READ])
def list_rule_blocks(
    request: Request, user: CurrentUser, registry: SourceReg, response: Response, query: ListParams
) -> Page[RuleBlockResponse]:
    """List every rule block, ``_source`` first, each field's in the order it runs.

    Its ``ETag`` is the ``If-Match`` a reorder takes. Takes no filter or order_by.
    """
    store = _store(registry)
    ingest = store.read()
    compiled = _compiled(registry, ingest)
    response.headers["ETag"] = order_etag(ingest.order)
    blocks = [*_blocks(compiled, "_source"), *_blocks(compiled, "_org_id")]
    return paginate(_readable_blocks(request, user, registry, blocks), query)


@router.post(
    "/rules/order",
    response_model=RuleOrderResponse,
    responses={
        409: {
            "description": (
                "The list names other blocks than the field has now, because a source or a "
                "binding changed since it was read (code order_conflict, the current list in "
                "blocks), or the file of a bound compatibility profile doesn't load (code "
                "file_unreadable)"
            ),
        },
        **_REFUSED,
    },
    dependencies=[_WRITE],
)
def reorder_rule_blocks(
    body: RuleOrderRequest,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> RuleOrderResponse:
    """Set the order one field's rule blocks run in.

    ``If-Match`` is required, and a stale one answers 412 with the current ETag.
    The pinned ``default`` keeps its place last. A rules-only change is one the
    receiver reloads where it stands, so ``reload`` answers ``hot``.
    """
    store = _store(registry)
    named = body.blocks

    def attempt() -> CompiledRules:
        order, head = store.order_at_head()
        preconditions.check(order_etag(order))
        problems = [
            RuleProblem(f"blocks.{index}", f"{block_id!r} is listed twice")
            for index, block_id in enumerate(named)
            if named.index(block_id) != index
        ]
        ingest = replace(store.read(), order=order)
        if unread := ingest.unread_bound(registry.get_all_sources(states=("active",))):
            raise UnreadableResourceError(f"compatibility profiles don't load: {unread}")
        compiled = _compiled(registry, ingest)
        pinned = {block.id for block in compiled.blocks[body.target] if block.pinned}
        problems += [
            RuleProblem(f"blocks.{index}", f"{block_id!r} is pinned and keeps its place")
            for index, block_id in enumerate(named)
            if block_id in pinned
        ]
        if problems:
            raise _refuse("invalid_order", "The order is not one the rule set can take", problems)
        movable = _movable(compiled, body.target)
        if sorted(named) != sorted(movable):
            raise ProblemError(
                409,
                f"The {body.target} blocks are not the ones listed: send every one of them",
                code="order_conflict",
                target=body.target,
                blocks=movable,
            )
        desired = order.with_ids(body.target, named)
        response.headers["ETag"] = order_etag(desired)
        reordered = _compiled(registry, replace(ingest, order=desired))
        if not dry_run:
            store.put_order(desired, user.user_id, base_revision=head)
        return reordered

    reordered = request.app.state.gitcrud.retry_on_conflict(attempt)
    if dry_run:
        return RuleOrderResponse(
            target=body.target,
            blocks=_blocks(reordered, body.target),
            **_apps_fields(None, dry_run=True),
        )
    audit_resource_change(user.user_id, "ingest_rules", body.target, "reordered", {"blocks": named})
    held = store.writes.routing
    apply_routing_headers(response, held)
    if held.review_required:
        return RuleOrderResponse(
            target=body.target,
            blocks=_blocks(reordered, body.target),
            **_apps_fields(None, dry_run=False),
            **review_fields(held),
        )
    apps = reconcile_derived_apps(request, user, registry)
    return RuleOrderResponse(
        target=body.target,
        blocks=_blocks(reordered, body.target),
        **_apps_fields(apps, dry_run=False),
    )


# -- Compatibility -----------------------------------------------------------


def _binding_refusals(
    setting: CompatSetting, registry: Any, ingest: IngestRules
) -> list[RuleProblem]:
    """What would stop the deployment's bindings compiling for the sources that take them."""
    problems = binding_problems(setting.profiles, ingest.profiles, field="profiles")
    mine = bound_versions(setting.profiles, ingest.profiles)
    theirs: list[tuple[str, dict[str, str]]] = []
    for source in registry.get_all_sources(states=("active", "dormant")):
        if source.compat_profiles is None:
            problems += rule_id_problems(
                setting.profiles, ingest.profiles, source.source, field="profiles"
            )
        else:
            theirs.append(
                (source.source, bound_versions(effective_bindings(source, ingest), ingest.profiles))
            )
    return problems + version_problems(mine, theirs, field="profiles")


@router.get("/compat", response_model=CompatResponse, dependencies=[_READ])
def get_compat(registry: SourceReg, response: Response) -> CompatResponse:
    """Get the profiles every source binds unless it names its own list. Its ``ETag`` is an apply's ``If-Match``."""
    setting = _store(registry).compat()
    response.headers["ETag"] = compat_etag(setting)
    return CompatResponse(profiles=setting.profiles)


@router.put(
    "/compat", response_model=CompatWriteResponse, responses=_REFUSED, dependencies=[_WRITE]
)
def apply_compat(
    body: CompatSetting,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> CompatWriteResponse:
    """Set the profiles every source binds unless it names its own list.

    ``If-Match`` is required. Each binding must name a stored profile, a version it
    publishes and only opt-in rows it offers, and one version of a profile compiles
    per deployment, so a version another source binds differently is refused with
    422 ``invalid_binding``. A rules-only change answers ``reload: hot``.
    """
    store = _store(registry)

    def attempt() -> None:
        setting, head = store.compat_at_head()
        preconditions.check(compat_etag(setting))
        ingest = IngestRules(store.order(), store.profiles(), tuple(body.profiles))
        problems = _binding_refusals(body, registry, ingest)
        if problems:
            raise _refuse(
                "invalid_binding", "The bindings are not ones the receiver can compile", problems
            )
        if not dry_run:
            store.put_compat(body, user.user_id, base_revision=head)

    request.app.state.gitcrud.retry_on_conflict(attempt)
    response.headers["ETag"] = compat_etag(body)
    if dry_run:
        return CompatWriteResponse(profiles=body.profiles, **_apps_fields(None, dry_run=True))
    audit_resource_change(
        user.user_id,
        "ingest_compat",
        "deployment",
        "updated",
        {"profiles": [binding.profile for binding in body.profiles]},
    )
    held = store.writes.routing
    apply_routing_headers(response, held)
    if held.review_required:
        return CompatWriteResponse(
            profiles=body.profiles, **_apps_fields(None, dry_run=False), **review_fields(held)
        )
    apps = reconcile_derived_apps(request, user, registry)
    return CompatWriteResponse(profiles=body.profiles, **_apps_fields(apps, dry_run=False))


@router.get("/compat-profiles", response_model=Page[CompatProfileSummary], dependencies=[_READ])
def list_compat_profiles(registry: SourceReg, query: ListParams) -> Page[CompatProfileSummary]:
    """List the stored compatibility profiles by id, each at its current version. Takes no filter or order_by."""
    rows = []
    for profile_id, profile in sorted(_store(registry).profiles().items()):
        entry = profile.versions[profile.current]
        rows.append(
            CompatProfileSummary(
                id=profile_id,
                resource_type=profile.resource_type,
                current=profile.current,
                versions=sorted(profile.versions),
                title=entry.title,
                description=entry.description,
                covers=entry.covers,
                targets=entry.targets,
                opt_in=entry.opt_in,
            )
        )
    return paginate(rows, query)


@router.get(
    "/compat-profiles/{profile}",
    response_model=CompatProfile,
    responses={
        404: {"description": "No such profile is stored"},
        409: {"description": "Its stored file doesn't load (code file_unreadable)"},
    },
    dependencies=[_READ],
)
def get_compat_profile(profile: str, registry: SourceReg, response: Response) -> CompatProfile:
    """Get one compatibility profile with every version it publishes."""
    try:
        held = _store(registry).profile(profile)
    except CompatProfileNotFoundError:
        raise ProblemError(
            404, f"Compatibility profile {profile!r} not found", code="not_found"
        ) from None
    response.headers["ETag"] = profile_etag(held)
    return held


# -- Listeners ---------------------------------------------------------------


class ListenerCredential(BaseModel):
    """An accepted ingest credential that covers a listener."""

    org: str = Field(description="The org that owns it")
    name: str = Field(description="The credential id")
    listeners: list[IngestListener] = Field(description="Every listener it covers")


class IngestListenerResponse(BaseModel):
    """A receiver listener that authenticates a bearer token."""

    name: IngestListener = Field(description="The listener, by its transport label")
    token_required: bool = Field(
        description="A request without a valid token is refused with 401. True with a "
        "credential_count of 0 is a closed listener: no operator's token gets in, while "
        "the engine's own synthetic-data token still does on http"
    )
    credential_count: int = Field(
        description="Accepted ingest credentials that list it, the engine's own not counted"
    )
    credentials: list[ListenerCredential] = Field(
        default_factory=list,
        description="Those in orgs the caller reads, so it can be shorter than credential_count",
    )
    closed_reason: str | None = Field(
        default=None,
        description="Why every listener reads as closed, when the closed list cannot be read",
    )
    receiver_in_step: bool | None = Field(
        default=None,
        description="True only where the receiver's config holds the auth block, mode and "
        "secret source, that token_required calls for: in the deploy repo as this engine last "
        "had it, and on Compose in the rendered file too. False otherwise, and where that "
        "cannot be compared. Sending the same change again writes it. Null on a dry run",
    )
    restart_command: str | None = Field(
        default=None,
        description="The command an operator runs to restart the receiver here. None where the "
        "platform restarts it itself",
    )
    restart_required: list[str] = Field(
        default_factory=list,
        description="One command per app still to restart before this listener behaves as "
        "token_required says. Set until the app reports a start since the change. Empty "
        "where a chart restarts it",
    )


class IngestListenerWriteResponse(IngestListenerResponse):
    """The listener as opening it leaves it."""

    dry_run: bool = Field(description="Nothing was written: this is what the write would do")
    apps_synced: list[str] = Field(
        default_factory=list, description="The app overlays the change rewrote"
    )
    apps_sync_error: str | None = Field(
        default=None, description="Why the app overlays were not brought into step, if not"
    )
    restart_required: list[str] = Field(
        default_factory=list, description="One command per app that cannot take the change in place"
    )


def _list_trouble(exc: BaseException) -> tuple[str, int | None]:
    """Why the closed list could not be read or saved, and the ``Retry-After`` seconds.

    The sentence is shown to a person as it stands, so it says why and leaves what to
    do next to the caller.
    """
    if isinstance(exc, ListWriteRefusedError) and exc.__cause__ is not None:
        exc = exc.__cause__
    if isinstance(exc, GitopsRefusedError):
        return "The git server refused the engine's change. The engine log says why.", None
    if isinstance(exc, GitopsUnavailableError) and exc.cloned:
        return "The engine hasn't finished loading its settings.", exc.retry_after_seconds
    if isinstance(exc, GitopsUnavailableError) and exc.unrecovered:
        return (
            "The engine hasn't finished undoing an earlier change to its settings that failed.",
            exc.retry_after_seconds,
        )
    if isinstance(exc, GitopsRemoteError):
        after = getattr(exc, "retry_after_seconds", 1)
        if exc.unconfirmed:
            return CHANGE_UNCONFIRMED_WHY, after
        if exc.transient:
            return "The engine can't reach the git server that stores its settings.", after
        return (
            "The engine can't use the git server that stores its settings. "
            "The engine log says why.",
            None,
        )
    if isinstance(exc, UnreadableListenersError):
        return (
            "The list is damaged, so fix governance/settings/ingest_listeners.yaml in the "
            "engine's settings. It holds token_required: followed by the closed listeners, "
            "such as [http, otlp].",
            None,
        )
    if isinstance(exc, ListNotReadError):
        return "The engine couldn't read the list of closed listeners.", 1
    if isinstance(exc, OSError):
        return "The engine couldn't write to its settings. The engine log says why.", None
    return listener_list_failure(exc)


def _not_saved(request: Request, exc: BaseException) -> ProblemError:
    """503 for a listener write the closed list did not take, its own text logged."""
    why, retry_after = _list_trouble(exc)
    return ProblemError(
        503,
        hide_backend_text(
            why,
            exc,
            event="closed ingest listeners not saved",
            route=route_template(request.scope),
        ),
        code=ErrorCode.SERVICE_UNAVAILABLE,
        headers={} if retry_after is None else {"Retry-After": str(retry_after)},
        service="gitops",
    )


def _read_tenancy(request: Request) -> Tenancy:
    """Raises: ProblemError: 503 when an org or ingest credential file cannot be read."""
    try:
        return Tenancy.read(request.app.state.org_registry)
    except OSError as exc:
        raise ProblemError(
            503,
            hide_backend_text(
                "The engine couldn't read its organisations and ingest credentials. "
                "The engine log says why.",
                exc,
                event="ingest listeners not read",
                route=route_template(request.scope),
            ),
            code=ErrorCode.SERVICE_UNAVAILABLE,
        ) from exc


def _auth_sent(block: Any) -> tuple[Any, Any]:
    """The mode of a receiver ``auth`` block, and in ``mode: bearer`` where its tokens are."""
    held = block if isinstance(block, dict) else {}
    mode = held.get("mode")
    return mode, get_path(held, "bearer.secret_source") if mode == "bearer" else None


def _in_step(request: Request, tenancy: Tenancy) -> frozenset[IngestListener]:
    """The listeners whose auth block is, everywhere the engine holds it, the one it should be.

    None is while the closed list, the deploy repo or a receiver's config can't be
    read, or where there is no receiver config to compare.
    """
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None or tenancy.list_error is not None:
        return frozenset()
    settings = request.app.state.settings
    try:
        held = [
            (app.descriptor.routing_paths, appconfig.delivered_configs(gc, settings, app))
            for app in instances.instances_routed_by(gc, "receiver")
        ]
    except Exception as exc:  # a config that cannot be read cannot be said to agree
        logger.warning("receiver config not compared", error=str(exc))
        return frozenset()
    if not held or not all(configs for _paths, configs in held):
        return frozenset()
    wanted = compile_listener_auth(tenancy, settings.secrets)
    agreed: set[IngestListener] = set()
    for listener, auth in wanted.items():
        block = f"{LISTENER_SECTIONS[listener]}{AUTH_BLOCK_SUFFIX}"
        sent = [
            _auth_sent(get_path(config, paths[block]))
            for paths, configs in held
            for config in configs
        ]
        if all(found == _auth_sent(auth) for found in sent):
            agreed.add(listener)
    return frozenset(agreed)


def _restart_command(settings: Any) -> str | None:
    """The command that restarts the receiver here, None where the platform restarts it."""
    if DeployTarget(settings.deployment.target) is not DeployTarget.DOCKER:
        return None
    apps = catalogue.APP_CATALOGUE.values()
    receiver = next(app.service for app in apps if app.routing_compiler == "receiver")
    return appconfig.apply_command(settings).format(service=receiver)


def _started(settings: Any, telemetry_name: str) -> float | None:
    """When the app reporting as *telemetry_name* last started, None where that can't be read."""
    try:
        client = get_interactive_clickhouse_client(settings)
        database = settings.clickhouse.effective_data_database
        return OperationalReader(client, database).status(telemetry_name).started_epoch
    except Exception as exc:  # whatever stops the read, the restart can't be confirmed
        logger.warning("app start not read", app=telemetry_name, error=str(exc))
        return None


def _awaiting_restart(settings: Any) -> dict[IngestListener, list[str]]:
    """The command each listener still waits on, forgetting those a later start has taken."""
    recorded = appconfig.listener_restarts(settings)
    started = {
        name: _started(settings, name)
        for name in {restart.telemetry_name for restart in recorded.values()}
    }
    waiting: dict[IngestListener, list[str]] = {}
    taken: dict[IngestListener, appconfig.ListenerRestart] = {}
    for listener, restart in recorded.items():
        start = started[restart.telemetry_name]
        # A start time may carry whole seconds only, so such a one in the write's second may precede it.
        if start is not None and start > (restart.since if start % 1 else int(restart.since)):
            taken[listener] = restart
        else:
            waiting[listener] = [restart.command]
    if taken:
        appconfig.drop_listener_restarts(settings, taken)
    return waiting


def _listener(
    tenancy: Tenancy,
    listener: IngestListener,
    *,
    shown: set[str] | None,
    closed_reason: str | None = None,
    restart_required: list[str] | None = None,
    receiver_in_step: bool | None = None,
    restart_command: str | None = None,
) -> IngestListenerResponse:
    holders = listing_credentials(tenancy, listener)
    return IngestListenerResponse(
        closed_reason=closed_reason,
        restart_required=restart_required or [],
        receiver_in_step=receiver_in_step,
        restart_command=restart_command,
        name=listener,
        token_required=listener in listeners_needing_token(tenancy),
        credential_count=len(holders),
        credentials=_covering(holders, shown),
    )


def _shown_orgs(request: Request, user: CurrentUser) -> set[str] | None:
    """The orgs whose credentials *user* may be told of, None for every org."""
    return held_org_names(request, user, scopes_dict["org_read"])


def _covering(
    credentials: list[IngestCredential], shown: set[str] | None
) -> list[ListenerCredential]:
    return [
        ListenerCredential(org=c.org, name=c.name, listeners=c.listeners)
        for c in credentials
        # A relay credential is shown only to a caller who reads every org.
        if shown is None or (c.relay is None and c.org in shown)
    ]


def _in_use(
    listener: IngestListener, holders: list[IngestCredential], shown: set[str] | None
) -> ProblemError:
    """409 ``listener_in_use``, naming the holders the caller may be told of."""
    seen = _covering(holders, shown)
    named = [f"'{c.name}' of org '{c.org}'" for c in seen]
    if hidden := len(holders) - len(seen):
        named.append(f"{hidden} you can't read")
    return ProblemError(
        409,
        f"Listener '{listener}' is covered by ingest credential {', '.join(named)}. Delete the "
        "credential, or remove the listener from it, first",
        code="listener_in_use",
    )


@router.get(
    "/listeners",
    response_model=Page[IngestListenerResponse],
    dependencies=[Depends(require_action(scopes_dict["org_read"]))],
)
def list_ingest_listeners(
    user: CurrentUser, request: Request, query: ListParams
) -> Page[IngestListenerResponse]:
    """List the receiver's token listeners and which need one. Takes no filter or order_by."""
    tenancy = Tenancy.read(request.app.state.org_registry)
    reason = None if tenancy.list_error is None else _list_trouble(tenancy.list_error)[0]
    waiting = _awaiting_restart(request.app.state.settings)
    agreed = _in_step(request, tenancy)
    shown = _shown_orgs(request, user)
    command = _restart_command(request.app.state.settings)
    listeners = [
        _listener(
            tenancy,
            name,
            closed_reason=reason,
            restart_required=waiting.get(name),
            receiver_in_step=name in agreed,
            restart_command=command,
            shown=shown,
        )
        for name in BEARER_LISTENERS
    ]
    return paginate(listeners, query)


def _unreadable_credential_files(
    listener: IngestListener, names: frozenset[str], shown: set[str] | None
) -> ProblemError:
    """409 ``ingest_credentials_unreadable``, naming the files to a caller who reads every org."""
    files = ", ".join(f"ingest-credentials/{name}.yaml" for name in sorted(names))
    told = (
        f": {files}. Fix or remove the file"
        if shown is None
        else ". An administrator of every org has to fix the file"
    )
    return ProblemError(
        409,
        f"Listener '{listener}' stays closed while an ingest credential file can't be read, "
        f"since it may cover it{told}, then open the listener",
        code="ingest_credentials_unreadable",
    )


def _write_listener(
    request: Request, listener: IngestListener, *, user: CurrentUser, close: bool, dry_run: bool
) -> IngestListenerResponse | None:
    """Add *listener* to the closed list where *close*, else drop it from the list.

    Returns:
        What the write would leave, on a dry run only.

    Raises:
        ProblemError: 409 ``ingest_credentials_unreadable`` while a credential file
            cannot be read, ``listener_in_use`` while an accepted credential lists it,
            ``ingest_listeners_unreadable`` while the stored list cannot be read, or
            ``conflict`` when another write moved the list first, or 503 when the list
            could not be read or saved.
    """
    registry = request.app.state.org_registry
    # Held from the read to the write, so no credential write moves the list between the two.
    held = nullcontext() if dry_run else registry.bearer_lock
    try:
        with held:
            tenancy = _read_tenancy(request)
            if not close and tenancy.unreadable_credentials:
                raise _unreadable_credential_files(
                    listener,
                    tenancy.unreadable_credentials,
                    _shown_orgs(request, user),
                )
            holders = listing_credentials(tenancy, listener)
            if not close and (unread := unreadable_orgs_listing(tenancy, listener)):
                raise UnreadableOrgError(sorted(unread))
            if holders and not close:
                raise _in_use(listener, holders, _shown_orgs(request, user))
            # Read first, so a dry run answers as the write would.
            registry.token_listeners.get()
            if dry_run:
                return IngestListenerResponse(
                    name=listener,
                    token_required=close,
                    credential_count=len(holders),
                    credentials=_covering(holders, _shown_orgs(request, user)),
                    restart_command=_restart_command(request.app.state.settings),
                )
            write = registry.token_listeners.require if close else registry.token_listeners.release
            write([listener], actor=user.user_id)
    except UnreadableListenersError as exc:
        raise unreadable_listeners(exc) from exc
    except ConcurrencyConflictError as exc:
        raise ProblemError(
            409,
            "Someone else saved a change at the same moment, so this one wasn't stored",
            code=ErrorCode.CONFLICT,
        ) from exc
    except (ListNotReadError, ListWriteRefusedError, GitopsRemoteError, OSError) as exc:
        raise _not_saved(request, exc) from exc
    return None


def _listener_now(
    request: Request, listener: IngestListener, *, user: CurrentUser
) -> IngestListenerResponse:
    """*listener* from one read of the state a write and its reconcile left."""
    tenancy = _read_tenancy(request)
    error = tenancy.list_error
    return _listener(
        tenancy,
        listener,
        closed_reason=None if error is None else _list_trouble(error)[0],
        receiver_in_step=listener in _in_step(request, tenancy),
        restart_command=_restart_command(request.app.state.settings),
        shown=_shown_orgs(request, user),
    )


_LISTENER_WRITE = [
    Depends(require_action(scopes_dict["org_ingest_credentials_write"])),
    Depends(require_ingest_listeners_reauth),
]
_LIST_REFUSALS = (
    "ingest_listeners_unreadable: the stored list of closed listeners cannot be read. "
    "conflict: another write moved the list first"
)


async def _listener_write(
    request: Request,
    listener: IngestListener,
    *,
    user: CurrentUser,
    close: bool,
    dry_run: bool,
) -> IngestListenerWriteResponse:
    """Close or open *listener*, then bring the apps into step."""
    previewed = await run_blocking(
        functools.partial(
            _write_listener, request, listener, user=user, close=close, dry_run=dry_run
        )
    )
    if previewed is not None:
        stored = previewed.model_dump(exclude={"restart_required"})
        return IngestListenerWriteResponse(**stored, dry_run=True)
    change = "closed" if close else "opened"
    audit_resource_change(user.user_id, "ingest_listener", listener, change)
    synced = await run_blocking(functools.partial(reconcile_tenancy, request, user))
    try:
        written = await run_blocking(functools.partial(_listener_now, request, listener, user=user))
    except ProblemError as exc:
        raise ProblemError(
            503,
            f"Listener '{listener}' is {change}, but the engine couldn't read it back. "
            "Read it again before sending this again",
            code=ErrorCode.CHANGE_UNCONFIRMED,
        ) from exc
    return IngestListenerWriteResponse(
        **written.model_dump(exclude={"restart_required"}),
        dry_run=False,
        apps_synced=list(synced.changes) if synced is not None else [],
        apps_sync_error=synced.error if synced is not None else None,
        restart_required=synced.restart_required if synced is not None else [],
    )


@router.post(
    "/listeners/{listener}/close",
    response_model=IngestListenerWriteResponse,
    dependencies=_LISTENER_WRITE,
    responses={409: {"description": _LIST_REFUSALS}},
)
async def close_ingest_listener(
    listener: IngestListener, user: CurrentUser, request: Request, dry_run: DryRun
) -> IngestListenerWriteResponse:
    """Make a listener take only requests with a token, from every org's senders.

    An org's admin can add an ingest credential to it from then. A sender without a
    token gets 401 once the receiver has the change. Closing a closed listener changes
    nothing.
    """
    return await _listener_write(request, listener, user=user, close=True, dry_run=dry_run)


@router.post(
    "/listeners/{listener}/open",
    response_model=IngestListenerWriteResponse,
    dependencies=_LISTENER_WRITE,
    responses={
        409: {
            "description": "listener_in_use: an ingest credential still lists it. "
            "ingest_credentials_unreadable: a credential file, which may list it, cannot be read. "
            + _LIST_REFUSALS
        }
    },
)
async def open_ingest_listener(
    listener: IngestListener, user: CurrentUser, request: Request, dry_run: DryRun
) -> IngestListenerWriteResponse:
    """Let a listener take requests without a token again.

    Only a listener no accepted ingest credential lists can be opened, and none while a
    credential file cannot be read. A record it then takes lands under the default tenant id. Opening an open listener changes nothing.
    """
    return await _listener_write(request, listener, user=user, close=False, dry_run=dry_run)
