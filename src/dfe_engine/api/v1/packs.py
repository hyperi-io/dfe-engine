#  Project:      dfe-engine
#  File:         api/v1/packs.py
#  Purpose:      List, plan, install, update and remove the packs the engine ships
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Packs router: versioned folders of content, each installed as one commit.

GET  /api/v1/packs                 -> The packs shipped and installed
GET  /api/v1/packs/{name}          -> One pack, its parameters and its objects
POST /api/v1/packs/{name}/plan     -> What a change would do, writing nothing
POST /api/v1/packs/{name}/install  -> Install it for the orgs named
POST /api/v1/packs/{name}/update   -> Move it to the version shipped, or to new settings
POST /api/v1/packs/{name}/remove   -> Remove it, leaving its tables
"""

import contextlib
import functools
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from scalo.api import CliHints, DryRun, ListParams, Page, ProblemError, paginate, scalo_extra
from scalo.concurrency import run_blocking
from scalo.logger import logger

import dfe_engine.packs
from dfe_engine.api.deps import (
    CurrentUser,
    get_hunt_config_registry_optional,
    get_source_registry,
    held_orgs,
    reads_every_org,
    refuse_unknown_orgs,
    registered_orgs,
    require_own_org_action,
    require_platform_action,
)
from dfe_engine.api.feed_writes import request_pass
from dfe_engine.api.middleware.console_reads import (
    read_under_budget,
    read_under_budget_on_dry_run,
)
from dfe_engine.api.pack_content import HUNTS, SOURCES, pack_content, results_tables
from dfe_engine.api.review import (
    ReviewFields,
    open_review_url,
    review_audit_detail,
    set_review_headers,
)
from dfe_engine.api.v1.apps import refresh_pushed
from dfe_engine.api.v1.sources import (
    MergedDeploysPass,
    converge_merged_deploys,
    deploy_due,
    has_deployed_table,
)
from dfe_engine.api.v1.system import deployment_facts
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.appmgmt.instances import HELMVARS_CLASS
from dfe_engine.appmgmt.relay_delivery import standing_fault
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.models import AuthContext
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.clickhouse.clickhouse_manager import console_read
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import (
    ConcurrencyConflictError,
    DeployRepoBusyError,
    GitCrud,
    ResourceExistsError,
    printable_name,
)
from dfe_engine.gitcrud.routing import WriteOutcome, WritePosture
from dfe_engine.gitops.branch_history import BranchHeads
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.governance.ch.models import org_user_name
from dfe_engine.hunts.rule_creation_service import service_from_settings
from dfe_engine.ingest.store import ORDER_SETTING, SETTINGS_CLASS
from dfe_engine.orgs.bound_records import take_gone_orgs_off_packs
from dfe_engine.orgs.models import ORG_NAME_PATTERN
from dfe_engine.packs.change import (
    Action,
    ContentRefusedError,
    PackChange,
    PackChangeError,
    Planner,
)
from dfe_engine.packs.console import CONSOLE_KINDS, push_body, push_console
from dfe_engine.packs.manifest import (
    Pack,
    PackError,
    PackName,
    ParameterType,
    load_pack,
    pack_names,
)
from dfe_engine.packs.record import (
    RECORD_CLASS,
    InstallRecord,
    StoredRecords,
    UnreadableRecordError,
    read_object,
    scan_records,
    shared_objects,
)
from dfe_engine.packs.reviews import ChangeName, open_reviews
from dfe_engine.source.deployment import SourceDeploymentStore
from dfe_engine.source.models import Source
from dfe_engine.source.registry import SourceNotFoundError, SourceUnreadableError
from dfe_engine.yaml_utils import yaml_parse_scope

router = APIRouter(prefix="/packs", tags=["Packs"], dependencies=[WRITE_TURN])

_READ = scopes_dict["packs_read"]
_WRITE = scopes_dict["packs_write"]


def shipped_packs_directory() -> Path:
    """FastAPI dependency: the directory holding one folder a pack the engine ships."""
    return Path(dfe_engine.packs.__path__[0])


PacksDirectory = Annotated[Path, Depends(shipped_packs_directory)]
_OrgName = Annotated[str, StringConstraints(pattern=ORG_NAME_PATTERN)]


# -- Request and response models ------------------------------


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Values for the pack's parameters, by name. Null takes the pack's default",
    )


class PackInstallRequest(_Settings):
    """The orgs a pack is for, and its parameters."""

    orgs: list[_OrgName] = Field(
        min_length=1, description="The registered orgs that see the pack and that its hunts read"
    )


class PackUpdateRequest(_Settings):
    """New settings for an installed pack. What is left out stays as installed."""

    orgs: list[_OrgName] | None = Field(
        default=None, min_length=1, description="The registered orgs, in place of the current ones"
    )


class PackPlanRequest(PackUpdateRequest):
    """The change to plan."""

    change: ChangeName | None = Field(
        default=None,
        description="The change to plan: an update where the pack is installed, else an install",
    )


class PackObjectChange(BaseModel):
    """What a change does to one object."""

    kind: str = Field(
        description=(
            "sources, rules, hunts, console/dashboards, console/searches, or helmvars for "
            "the values overlay of an app"
        )
    )
    name: str
    action: Action = Field(
        description=(
            "create, update, unchanged or delete. keep: an operator edited it, so the edits "
            "stay, and a hunt loses an org the install dropped and gains one it added. release: edited or used "
            "elsewhere, so it stays and is no longer the pack's. missing: an operator deleted "
            "it, so it stays deleted. The console keeps a dashboard or search edited there, "
            "whatever the action says"
        )
    )
    differs: list[str] = Field(
        default_factory=list,
        description="For a kept object, each path where it differs from the pack's",
    )


class PackChangeResponse(ReviewFields):
    """What a change did, or would do."""

    pack: str
    change: ChangeName
    dry_run: bool = Field(description="Whether this only says what the change would do")
    changed: bool = Field(description="Whether there is anything to write")
    from_version: str | None = None
    to_version: str | None = None
    objects: list[PackObjectChange] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    commit: str | None = Field(
        default=None,
        description="The one commit with the pack's objects and its install record",
    )
    sources_pending: list[str] = Field(
        default_factory=list,
        description=(
            "Sources with a table the engine creates next, or once the review merges. GET the "
            "pack to see them land"
        ),
    )
    sources_removing: list[str] = Field(
        default_factory=list,
        description="Deleted sources whose apps and Search entry the engine takes down next",
    )
    topics_left: list[str] = Field(
        default_factory=list,
        description=(
            "Kafka topics of the sources the change deletes. They stay, as the tables do, and "
            "the operator deletes them on the broker"
        ),
    )


class PackReview(BaseModel):
    """The open review that holds a change of a pack."""

    branch: str = Field(description="The review branch")
    change: ChangeName = Field(description="What merging it does to the pack")
    url: str | None = Field(
        default=None,
        description="The review PR. Null in the list, and where the forge gives no open one",
    )


class PackSummary(BaseModel):
    """One pack, shipped or installed."""

    name: str
    title: str = ""
    summary: str = ""
    licence: str = ""
    version: str | None = Field(
        default=None, description="The version shipped, null once the engine no longer ships it"
    )
    installed_version: str | None = Field(default=None, description="Null where not installed")
    update_available: bool = False
    orgs: list[str] = Field(default_factory=list, description="The orgs it is installed for")
    problem: str | None = Field(
        default=None,
        description="Why the shipped folder or the install record can't be used",
    )
    review: PackReview | None = Field(
        default=None,
        description=(
            "The newest review opened for the pack and not yet merged, null where there is none. "
            "One closed without merging counts until its branch is deleted"
        ),
    )


class PackParameter(BaseModel):
    """One value a pack asks for."""

    name: str
    type: ParameterType
    description: str
    default: Any = None
    secret: bool = Field(
        default=False, description="It takes a reference to a secret, never the secret itself"
    )
    value: Any = Field(default=None, description="The value set at install, null for the default")


class PackObject(BaseModel):
    """One object an installed pack owns."""

    kind: str
    name: str
    state: Literal["installed", "edited", "missing"] = Field(
        description="edited and missing are an operator's doing, which an update leaves alone"
    )
    applied: bool | None = Field(
        default=None,
        description=(
            "For a source with a table of its own: whether that is deployed. For a dashboard "
            "or search: whether the console held the pack when last asked. Null for the rest"
        ),
    )


_PLATFORM = "Null for a caller who doesn't read every org"


class PackContent(BaseModel):
    """One object a pack installed, or would install."""

    kind: str = Field(
        description=(
            "Its content directory, such as feeds or console/dashboards, or helmvars for an "
            "app's settings that came with an installed pack"
        )
    )
    name: str


class PackApp(BaseModel):
    """An app a pack needs."""

    app: str
    source: str | None = Field(
        default=None, description="The source it runs for, null for a stack-wide app"
    )


class PackDetail(PackSummary):
    """One pack in full."""

    contents: list[PackContent] | None = Field(
        default=None,
        description=(
            "What the pack installed, from its install record, whatever the engine ships now. "
            "For a pack not installed, the content its install would bring. Null where the "
            "record or the shipped folder can't be read, and for a caller who doesn't read "
            "every org"
        ),
    )
    needs_dfe: str | None = Field(default=None, description=f"The DFE versions. {_PLATFORM}")
    needs_packs: list[str] | None = Field(default=None, description=_PLATFORM)
    needs_apps: list[PackApp] | None = Field(default=None, description=_PLATFORM)
    parameters: list[PackParameter] | None = Field(default=None, description=_PLATFORM)
    objects: list[PackObject] | None = Field(default=None, description=_PLATFORM)
    unfinished: list[str] | None = Field(
        default=None,
        description=(
            "What the engine's last background pass could not do for any pack or source, each "
            "with its reason. The next pass tries it again. Null before the engine's first "
            "pass, and for a caller who doesn't read every org"
        ),
    )


# -- Reading --------------------------------------------------


def _gitcrud(request: Request) -> GitCrud:
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        raise ProblemError(
            503, "packs install into a deploy repo, and this one has none", code="not_configured"
        )
    return gc


def _shipped(directory: Path, name: str) -> Pack:
    """Return a shipped pack.

    Raises:
        ProblemError: 404 when the engine ships none of that name, 422 when its folder is broken.
    """
    if name not in pack_names(directory):
        raise ProblemError(404, f"This engine ships no pack {name!r}", code="not_found")
    try:
        return load_pack(directory / name)
    except PackError as exc:
        raise _refused(exc) from exc


def _repo_read(request: Request) -> contextlib.AbstractContextManager[None]:
    """Hold the deploy repo at one revision, or do nothing where there is none."""
    gc = getattr(request.app.state, "gitcrud", None)
    return gc.reading() if gc is not None else contextlib.nullcontext()


def _stored(request: Request) -> StoredRecords:
    """Return every install record, none where there is no deploy repo to hold one."""
    gc = getattr(request.app.state, "gitcrud", None)
    return scan_records(gc) if gc is not None else StoredRecords({}, {})


def _summary(directory: Path, name: str, record: InstallRecord | None) -> PackSummary:
    """Describe a pack from its folder and its record. A broken folder is a pack with a problem."""
    summary = PackSummary(name=name)
    if name in pack_names(directory):
        try:
            manifest = load_pack(directory / name).manifest
        except PackError as exc:
            summary.problem = str(exc)
        else:
            summary.title, summary.summary = manifest.title, manifest.summary
            summary.licence, summary.version = manifest.licence, manifest.version
    if record is not None:
        summary.installed_version = record.version
        summary.orgs = list(record.orgs)
        summary.update_available = summary.version not in (None, record.version)
    return summary


def _visible(
    request: Request,
    user: AuthContext,
    directory: Path,
    stored: StoredRecords,
    only: str | None = None,
) -> list[PackSummary]:
    """List what the caller may see: every pack, or those installed for an org it holds.

    Args:
        request: The request.
        user: The caller.
        directory: The shipped packs.
        stored: The install records.
        only: The one pack to describe, None for all of them.
    """
    everything = reads_every_org(request, user, _READ)
    names = {*pack_names(directory), *stored.good, *stored.broken} if everything else stored.good
    held = {org.name for org in held_orgs(request, user, _READ)}
    shown = []
    for name in sorted(names):
        if only not in (None, name):
            continue
        record = stored.good.get(name)
        mine = [org for org in record.orgs if everything or org in held] if record else []
        if not everything and not mine:
            continue
        shown_as = {"name": printable_name(name), "orgs": mine}
        summary = _summary(directory, name, record).model_copy(update=shown_as)
        if name in stored.broken:
            summary.problem = str(stored.broken[name])
        shown.append(summary)
    if not everything:
        # The caller isn't told of a record that may be another org's.
        for problem in stored.broken.values():
            logger.warning("install record left out of a listing", error=str(problem))
    return shown


def _listed_refs(request: Request) -> dict[bytes, bytes] | None:
    """Return what the deploy repo's remote lists. Call it before entering ``_repo_read``."""
    gc = getattr(request.app.state, "gitcrud", None)
    return gc.repo.listed_refs() if gc is not None else None


def _branch_heads(request: Request, listed: Mapping[bytes, bytes] | None) -> BranchHeads | None:
    """Return the *listed* branches beside main as held now, None where there is no deploy repo."""
    gc = getattr(request.app.state, "gitcrud", None)
    return gc.repo.heads_among(listed) if gc is not None else None


def _add_reviews(request: Request, packs: Sequence[PackSummary], heads: BranchHeads | None) -> None:
    """Give each pack its open review among *heads*."""
    if heads is None or not packs:
        return
    try:
        waiting = open_reviews(_gitcrud(request), heads, {pack.name for pack in packs})
    except Exception as exc:  # whatever a missing or damaged Git object raises, the packs are read
        logger.warning("pack reviews unreadable", error=type(exc).__name__, reason=str(exc))
        return
    for pack in packs:
        if (found := waiting.get(pack.name)) is not None:
            pack.review = PackReview(branch=found.branch, change=found.change)


@router.get(
    "", response_model=Page[PackSummary], dependencies=[Depends(require_own_org_action(_READ))]
)
def list_packs(
    query: ListParams, user: CurrentUser, request: Request, directory: PacksDirectory
) -> Page[PackSummary]:
    """List the packs this engine ships and the packs installed.

    A caller held to its orgs sees the packs installed for them, and nothing else.
    """
    listed = _listed_refs(request)
    with _repo_read(request):
        stored, heads = _stored(request), _branch_heads(request, listed)
    shown = _visible(request, user, directory, stored)
    _add_reviews(request, shown, heads)
    return paginate(shown, query)


@router.get(
    "/{name}",
    response_model=PackDetail,
    dependencies=[Depends(require_own_org_action(_READ))],
    openapi_extra=scalo_extra(cli=CliHints(aliases=("show",))),
)
@yaml_parse_scope()
def get_pack(
    name: PackName, user: CurrentUser, request: Request, directory: PacksDirectory
) -> PackDetail:
    """Get one pack: its settings, and the state of each object it owns.

    A pack not installed for any org the caller holds answers 404, as one that isn't there.
    """
    listed = _listed_refs(request)
    with _repo_read(request):
        stored, heads = _stored(request), _branch_heads(request, listed)
        found = _visible(request, user, directory, stored, only=name)
        if not found:
            raise ProblemError(404, f"Pack {name!r} not found", code="not_found")
        detail = PackDetail(**found[0].model_dump())
        everything = reads_every_org(request, user, _READ)
        record = stored.good.get(name)
        if everything and detail.version is not None:
            pack = load_pack(directory / name)
            manifest = pack.manifest
            if name not in stored.broken:
                detail.contents = [PackContent(kind=i.kind, name=i.name) for i in pack.items]
            values = record.parameters if record is not None else {}
            detail.needs_dfe = manifest.needs.dfe
            detail.needs_packs = list(manifest.needs.packs)
            detail.needs_apps = [PackApp(**need.model_dump()) for need in manifest.needs.apps]
            detail.parameters = [
                PackParameter(name=key, value=values.get(key), **parameter.model_dump())
                for key, parameter in manifest.parameters.items()
            ]
        if everything:
            detail.objects = _object_states(request, record) if record is not None else []
        if everything and record is not None:
            detail.contents = [PackContent(kind=kind, name=held) for kind, held in record.hashes]
    if everything:
        detail.unfinished = getattr(request.app.state, "packs_unfinished", None)
    _add_reviews(request, [detail], heads)
    if detail.review is not None:
        detail.review.url = open_review_url(request, detail.review.branch)
    return detail


def _object_states(request: Request, record: InstallRecord) -> list[PackObject]:
    """Return what became of each object the pack wrote."""
    gc = _gitcrud(request)
    content = pack_content(request, gc)
    store = SourceDeploymentStore.from_settings(request.app.state.settings)
    deployed = {
        source.source: not deploy_due(source, store)
        for source in get_source_registry().get_all_sources()
        if has_deployed_table(source)
    }
    held = getattr(request.app.state, "packs_in_console", {}).get(record.name)
    shown = held is not None and held == push_body(record, org_user_name)["digest"]
    states = []
    for (kind, name), written in record.hashes.items():
        if kind in CONSOLE_KINDS:
            states.append(PackObject(kind=kind, name=name, state="installed", applied=shown))
            continue
        found = read_object(gc, (kind, name), content.engine_paths((kind, name)))
        now = found.hash if found is not None else None
        state = "missing" if now is None else "installed" if now == written else "edited"
        applied = deployed.get(name) if kind == SOURCES else None
        states.append(PackObject(kind=kind, name=name, state=state, applied=applied))
    return states


# -- Changing -------------------------------------------------


def _refused(
    exc: PackError | PackChangeError | ContentRefusedError | UnreadableRecordError,
) -> ProblemError:
    """Return the problem a refused change answers with."""
    if isinstance(exc, PackChangeError):
        status = 404 if exc.code == "pack_not_installed" else 409
        return ProblemError(status, str(exc), code=exc.code, objects=exc.objects)
    if isinstance(exc, ContentRefusedError):
        return ProblemError(422, str(exc), code="pack_content_refused")
    if isinstance(exc, UnreadableRecordError):
        return ProblemError(409, str(exc), code="pack_record_unreadable")
    return ProblemError(422, str(exc), code="invalid_pack")


@dataclass(frozen=True, slots=True)
class _Planned:
    """A change ready to commit."""

    name: ChangeName
    change: PackChange
    topics_left: list[str]
    # Each org the change puts on the pack, with when it was created.
    orgs: Mapping[str, str | None] = field(default_factory=dict)

    def response(self, *, dry_run: bool) -> PackChangeResponse:
        """Describe the change, before or after it is made."""
        change = self.change
        return PackChangeResponse(
            pack=change.pack,
            change=self.name,
            dry_run=dry_run,
            changed=not change.empty,
            from_version=change.from_version,
            to_version=change.record.version if change.record is not None else None,
            objects=[
                PackObjectChange(kind=o.kind, name=o.name, action=o.action, differs=list(o.differs))
                for o in change.objects
            ],
            warnings=list(change.warnings),
            topics_left=self.topics_left,
        )


def _topics_of(names: Collection[str], settings: Any) -> list[str]:
    """Return the topics the engine made for the sources named, none where it manages none."""
    from dfe_engine.kafka.topics import source_topic_names, topics_managed

    found: list[str] = []
    for name in names if topics_managed(settings) else ():
        with contextlib.suppress(SourceNotFoundError, SourceUnreadableError):
            found += source_topic_names(get_source_registry().get_source(name))
    return found


@yaml_parse_scope()
def _plan(
    request: Request, directory: Path, name: str, wanted: ChangeName | None, body: PackUpdateRequest
) -> _Planned:
    """Work a change out and check all of it.

    Raises:
        ProblemError: The change is refused, with nothing written.
    """
    gc = _gitcrud(request)
    if wanted is None:
        wanted = "update" if name in _stored(request).good else "install"
    content = pack_content(request, gc)
    settings = request.app.state.settings
    stack = deployment_facts(request, settings).stack
    # One budget for the whole plan, since a server that is down would cost each object its own.
    budget = console_read(settings.clickhouse.interactive_budget_seconds)
    try:
        with budget:
            planner = Planner(
                content.view,
                content.kinds,
                content.apps,
                stack=stack,
                database=settings.clickhouse.effective_data_database,
                console_sources=content.console_sources,
                has_console=content.has_console,
            )
            orgs: dict[str, str | None] = {}
            if wanted != "remove":
                # Those kept from the install too, since an org can be deleted after it.
                named = body.orgs or planner.orgs_of(name)
                created = {org.name: org.created_at for org in registered_orgs(request)}
                orgs = {org: created.get(org) for org in named}
                refuse_unknown_orgs(request, named)
            match wanted:
                case "install":
                    if not body.orgs:
                        raise ProblemError(
                            422, "name the orgs the pack is for", code="validation_error"
                        )
                    change = planner.install(_shipped(directory, name), body.orgs, body.parameters)
                case "update":
                    change = planner.update(_shipped(directory, name), body.orgs, body.parameters)
                case "remove":
                    change = planner.remove(name)
    except (PackError, PackChangeError, ContentRefusedError, UnreadableRecordError) as exc:
        raise _refused(exc) from exc
    going = change.touched(SOURCES, Action.DELETE)
    return _Planned(wanted, change, _topics_of(going, settings), orgs)


def _commit(request: Request, user: AuthContext, planned: _Planned) -> WriteOutcome:
    """Commit the whole change once, to main or to one review branch.

    Raises:
        ProblemError: 409 ``conflict`` when the deploy repo moved since the change was worked
            out, or ``pack_in_review`` when a review branch already installs the pack.
    """
    change, state = planned.change, request.app.state
    gc = _gitcrud(request)
    posture = WritePosture.from_settings(state.settings, forge=getattr(state, "forge", None))
    version = change.record.version if change.record is not None else change.from_version
    message = build_message(
        CommitContext(
            ctype="cfg",
            scope=change.pack,
            summary=f"{planned.name} pack {version}",
            actor=user.user_id,
            role=_WRITE,
        )
    )
    first = planned.name == "install"
    try:
        return posture.route(
            gc=gc,
            cls_name=RECORD_CLASS,
            name=change.pack,
            actor=user.user_id,
            title=message.splitlines()[0],
            write=lambda branch: gc.put_many(
                change.writes,
                user.user_id,
                message,
                branch=branch,
                deletions=change.deletions,
                base_revision=change.base_revision,
                create_only=first,
                edits=[(SETTINGS_CLASS, ORDER_SETTING)],
            ),
            create_only=first,
        )
    except ConcurrencyConflictError as exc:
        raise ProblemError(
            409,
            "the deploy repo changed while the pack was being checked, so send the request again",
            code="conflict",
        ) from exc
    except ResourceExistsError as exc:
        if exc.branch is None:
            raise ProblemError(
                409,
                "an object of the pack was just made, so send the request again",
                code="conflict",
            ) from exc
        raise ProblemError(
            409,
            f"review branch {exc.branch} already installs pack {change.pack!r}: merge it, or delete "
            "the branch of a review that was closed",
            code="pack_in_review",
        ) from exc


async def _make(
    request: Request,
    response: Response,
    user: AuthContext,
    planned: _Planned,
    *,
    dry_run: bool,
) -> PackChangeResponse:
    """Commit a planned change, and ask for the pass that brings what runs into step."""
    change = planned.change
    result = planned.response(dry_run=dry_run)
    if dry_run or change.empty:
        return result
    result.sources_removing = change.touched(SOURCES, Action.DELETE)
    # Read first, since a commit that landed mustn't answer with a fault of this engine's own files.
    settings = request.app.state.settings
    result.sources_pending = await run_blocking(functools.partial(_undeployed, settings, change))
    outcome = await run_blocking(functools.partial(_commit, request, user, planned))
    request_pass(request, outcome)
    audit_resource_change(
        user.user_id, "pack", change.pack, planned.name, review_audit_detail(outcome)
    )
    result.commit = outcome.commit_sha
    if outcome.review_required:
        set_review_headers(response, review_required=True, pr_url=outcome.pr_url)
        response.status_code = 202
        result.review_required = True
        result.pr_url, result.review_branch = outcome.pr_url, outcome.branch
        return result
    if (orgs := getattr(request.app.state, "org_registry", None)) is not None:
        take_off = functools.partial(
            take_gone_orgs_off_packs,
            actor=user.user_id,
            crud=_gitcrud(request),
            registry=orgs,
            held=planned.orgs,
        )
        try:
            result.warnings += [
                f"Org '{gone}' was deleted while the pack was being written, "
                "so it is not on the pack"
                for gone in await run_blocking(take_off)
            ]
        except (DeployRepoBusyError, GitopsRemoteError) as exc:
            logger.warning("a deleted org may still be on a pack", error=str(exc))
            result.warnings.append(
                "An org deleted while the pack was being written may still be named on it, "
                "since it couldn't be taken off"
            )
    refresh_pushed(settings, change.touched(HELMVARS_CLASS, Action.CREATE))
    # One pass does all that follows, so what an engine that stops leaves undone is found again.
    trigger = getattr(request.app.state, "merged_deploy_converge", None)
    if trigger is not None:
        trigger.request()
    return result


def _undeployed(settings: Any, change: PackChange) -> list[str]:
    """Return each source *change* writes with a table this engine has yet to make or alter."""
    written = [Source.model_validate(doc) for cls, _, doc in change.writes if cls == SOURCES]
    if not written:
        return []
    store = SourceDeploymentStore.from_settings(settings)
    return [source.source for source in written if deploy_due(source, store)]


async def converge_main(app: Any) -> MergedDeploysPass:
    """Bring what runs into step with main: its sources, then the packs installed on it.

    Everything is worked out from main and from what this engine has done, so whatever a
    pass can't do, the next one finds again. Where the deploy repo's remote doesn't answer,
    main here can be an old one, so the pass changes nothing.

    Args:
        app: The app, for its deploy repo and its console client.

    Returns:
        What was done, and in ``waiting`` what the packs still wait for.
    """
    gc = getattr(app.state, "gitcrud", None)
    if gc is not None and not await run_blocking(gc.repo.follow_remote):
        behind = MergedDeploysPass(waiting=["the deploy repo's remote didn't answer"])
        app.state.packs_unfinished = behind.waiting
        return behind
    outcome = await converge_merged_deploys(app)
    if gc is None:
        return outcome
    fault = await run_blocking(functools.partial(standing_fault, gc, app.state.settings))
    # Logged alone, because a pack's reader may not be told a relay credential exists.
    if fault and fault != getattr(app.state, "relay_fault", ""):
        logger.error("the deployed apps could lose a remote site's records", reason=fault)
    app.state.relay_fault = fault
    stored = await run_blocking(functools.partial(scan_records, gc))
    left = [str(problem) for problem in stored.broken.values()] + shared_objects(stored.good)
    left += await _follow_hunts(app, gc, stored.good.values())
    console = getattr(app.state, "hyperdx_client", None)
    if console is not None:
        read = functools.partial(run_blocking, functools.partial(_records_on_main, gc))
        # After the sources, which the dashboards read.
        held, refused = await push_console(console, read, org_user_name)
        left += refused
        if held is not None:
            app.state.packs_in_console = held
    for reason in left:
        logger.warning("pack not followed through", reason=reason)
    outcome.waiting += left
    app.state.packs_unfinished = [*outcome.errors, *outcome.waiting]
    return outcome


def _records_on_main(gc: GitCrud) -> StoredRecords | None:
    """Read the install records the remote's main holds now, or None where it doesn't answer."""
    with gc.repo.settled() as answered:
        return scan_records(gc) if answered else None


async def _follow_hunts(app: Any, gc: GitCrud, records: Collection[InstallRecord]) -> list[str]:
    """Do for the packs' hunts what a hunt's save does after its commit, once a change of them.

    Returns:
        One line for each hunt that can't be read, or with a results table that has no
        tenant policy yet.
    """
    state, settings = app.state, app.state.settings
    owned = {
        (o.id, o.hash, record.orgs) for record in records for o in record.objects if o.kind == HUNTS
    }
    names = sorted({name for name, _, _ in owned})
    # Read under the deploy repo's lock, which no ClickHouse call below holds.
    tables = await run_blocking(functools.partial(results_tables, gc, settings, names))
    hunts = get_hunt_config_registry_optional()
    if hunts is not None and (owned, tables) != getattr(state, "packs_hunts", (set(), {})):
        await run_blocking(hunts.committed_elsewhere)
    state.packs_hunts = owned, tables
    before: dict[str, Any] = getattr(state, "packs_hunts_fenced", {})
    fence = service_from_settings(settings).fence_targets
    state.packs_hunts_fenced = {
        name: targets
        for name, targets in tables.items()
        if targets is not None
        and (before.get(name) == targets or await run_blocking(functools.partial(fence, targets)))
    }
    return [
        f"{HUNTS}/{name}: "
        + (
            "it can't be read"
            if tables[name] is None
            else "its results table has no tenant policy yet"
        )
        for name in sorted(tables.keys() - state.packs_hunts_fenced.keys())
    ]


_REFUSED = (
    "Refused whole, nothing written: an object is already there (code pack_object_taken), "
    "something still reads an object that would go, needs the pack or is bound to an org it "
    "drops (code pack_in_use), a need isn't met (code pack_needs_unmet), the pack is installed "
    "with other settings (code pack_installed){also}, or an install record in the deploy repo "
    "doesn't parse (code "
    "pack_record_unreadable). ``objects`` names what stands in the way for pack_object_taken, "
    "pack_in_use and pack_needs_unmet, where that is an object or a pack"
)
_REFUSALS: dict[int | str, dict[str, Any]] = {
    404: {"description": "The engine ships no such pack, or it is not installed"},
    409: {"description": _REFUSED.format(also="")},
    422: {
        "description": (
            "The parameters don't fit or the folder is broken (code invalid_pack), an org isn't "
            "registered (code unknown_org), an install names no org (code validation_error), or "
            "the engine would refuse an object if it were saved by itself (code "
            "pack_content_refused)"
        )
    },
}

_WRITES: dict[int | str, dict[str, Any]] = {
    202: {
        "model": PackChangeResponse,
        "description": "Production+team sent the change to review (``review_required``)",
    },
    **_REFUSALS,
    409: {
        "description": _REFUSED.format(
            also=(
                ", a review branch already installs it (code pack_in_review), the deploy repo "
                "moved (code conflict, which alone is worth sending again)"
            )
        )
    },
}


@router.post(
    "/{name}/plan",
    response_model=PackChangeResponse,
    responses=_REFUSALS,
    dependencies=[Depends(require_platform_action(_WRITE)), Depends(read_under_budget)],
    openapi_extra=scalo_extra(read_only=True),
)
def plan_pack(
    name: PackName,
    user: CurrentUser,
    request: Request,
    directory: PacksDirectory,
    body: PackPlanRequest | None = None,
) -> PackChangeResponse:
    """Work out what a change to a pack would do on main, with every check the change runs.

    A pack that isn't installed needs ``orgs``, as its install does.
    """
    body = body or PackPlanRequest()
    return _plan(request, directory, name, body.change, body).response(dry_run=True)


@router.post(
    "/{name}/install",
    response_model=PackChangeResponse,
    responses=_WRITES,
    dependencies=[
        Depends(require_platform_action(_WRITE)),
        Depends(read_under_budget_on_dry_run),
    ],
)
async def install_pack(
    name: PackName,
    body: PackInstallRequest,
    user: CurrentUser,
    request: Request,
    response: Response,
    directory: PacksDirectory,
    dry_run: DryRun,
) -> PackChangeResponse:
    """Install a pack for the orgs named, as one commit.

    Nothing is taken over: an object that is already there fails the whole install. The
    same install again writes nothing.
    """
    wanted = PackUpdateRequest(orgs=body.orgs, parameters=body.parameters)
    planned = await run_blocking(
        functools.partial(_plan, request, directory, name, "install", wanted)
    )
    return await _make(request, response, user, planned, dry_run=dry_run)


@router.post(
    "/{name}/update",
    response_model=PackChangeResponse,
    responses=_WRITES,
    dependencies=[
        Depends(require_platform_action(_WRITE)),
        Depends(read_under_budget_on_dry_run),
    ],
)
async def update_pack(
    name: PackName,
    user: CurrentUser,
    request: Request,
    response: Response,
    directory: PacksDirectory,
    dry_run: DryRun,
    body: PackUpdateRequest | None = None,
) -> PackChangeResponse:
    """Move an installed pack to the version the engine ships, as one commit.

    An object an operator edited keeps the edits, and ``differs`` says where it is not what
    the pack holds. A hunt still loses an org the install dropped and gains one it added.
    """
    wanted = body or PackUpdateRequest()
    planned = await run_blocking(
        functools.partial(_plan, request, directory, name, "update", wanted)
    )
    return await _make(request, response, user, planned, dry_run=dry_run)


@router.post(
    "/{name}/remove",
    response_model=PackChangeResponse,
    responses=_WRITES,
    dependencies=[
        Depends(require_platform_action(_WRITE)),
        Depends(read_under_budget_on_dry_run),
    ],
)
async def remove_pack(
    name: PackName,
    user: CurrentUser,
    request: Request,
    response: Response,
    directory: PacksDirectory,
    dry_run: DryRun,
) -> PackChangeResponse:
    """Remove a pack as one commit, leaving its tables and their rows.

    An object an operator edited stays and becomes the operator's. Records still on a
    removed source's topics, sent and not loaded yet, are lost.
    """
    planned = await run_blocking(
        functools.partial(_plan, request, directory, name, "remove", PackUpdateRequest())
    )
    return await _make(request, response, user, planned, dry_run=dry_run)
