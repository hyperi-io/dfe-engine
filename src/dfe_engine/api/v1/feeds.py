#  Project:      dfe-engine
#  File:         api/v1/feeds.py
#  Purpose:      The rule feeds, the items each has, and where a person overrules one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Feeds router.

GET    /api/v1/feeds                              -> Every feed
GET    /api/v1/feeds/{name}                       -> One feed
PUT    /api/v1/feeds/{name}                       -> Create or replace a feed
DELETE /api/v1/feeds/{name}                       -> Remove a feed no group names
POST   /api/v1/feeds/{name}/sync                  -> Fetch it now
GET    /api/v1/feeds/{name}/items                 -> The items fetched from it
GET    /api/v1/feeds/{name}/items/{item}          -> One item, its text included
GET    /api/v1/feeds/{name}/items/{item}/choice   -> Where a person overrules the engine
PUT    /api/v1/feeds/{name}/items/{item}/choice   -> Overrule it
DELETE /api/v1/feeds/{name}/items/{item}/choice   -> Stop overruling it
"""

from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from scalo.api import ACCEPTED_RESPONSES, DryRun, ListParams, PreconditionHeaders, ProblemError
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    get_source_registry,
    refuse_unknown_orgs,
    require_own_org_action,
    require_platform_action,
)
from dfe_engine.api.feed_writes import (
    CONDITIONAL,
    NOT_CONFIGURED,
    UNREADABLE,
    Listed,
    commit,
    deploy_repo,
    doc_at_head,
    doc_etag,
    listed_page,
    mark_review,
    refuse_unknown_type,
    request_pass,
    to_review,
    unreadable,
    visible_groups,
    visible_orgs,
)
from dfe_engine.api.pack_owners import PACK_DESCRIPTION, orgs_told_of_packs, take_pack_owners
from dfe_engine.api.review import ReviewFields, review_audit_detail
from dfe_engine.api.task_manager import TaskOperation, accept_task
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.feeds.fetch import FetchState, review_waiting, unusable_branches
from dfe_engine.feeds.models import (
    FETCH_RECORD,
    CatalogueItem,
    Feed,
    FeedName,
    FetchRecord,
    RuleChoice,
    RuleGroup,
    item_id_problem,
)
from dfe_engine.feeds.reach import check_reach
from dfe_engine.feeds.rule_pass import PassStoppedError
from dfe_engine.feeds.schedule import FeedFetcher
from dfe_engine.feeds.states import HuntEntries, item_runs, take_hunt_entries
from dfe_engine.feeds.store import (
    CATALOGUE,
    CHOICES,
    FEEDS,
    GROUPS,
    HUNTS,
    RULES,
    BrokenFileError,
    FeedFiles,
    item_name,
    listed_apart,
    read,
    read_feed_files,
    take_feed_files,
)
from dfe_engine.feeds.upstream import Deadline
from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.routing import WriteOutcome, WritePosture
from dfe_engine.gitops.branch_history import BranchHeads
from dfe_engine.packs.feed_files import feed_files

router = APIRouter(prefix="/feeds", tags=["Rule feeds"], dependencies=[WRITE_TURN])

_FEEDS_READ = scopes_dict["feeds_read"]
_FEEDS_WRITE = scopes_dict["feeds_write"]
_GROUPS_READ = scopes_dict["rule_groups_read"]
_GROUPS_WRITE = scopes_dict["rule_groups_write"]

_ItemId = Annotated[str, Path(description="The item's id")]


class FeedSyncError(Exception):
    """A sync whose fetch failed, saying why."""


def _overrules_something(schema: dict[str, Any]) -> None:
    schema["anyOf"] = [
        {"required": ["off"], "properties": {"off": {"const": True}}},
        {"required": ["edit"], "properties": {"edit": {"type": "string"}}},
        {"required": ["sources"], "properties": {"sources": {"minProperties": 1}}},
    ]


class RuleChoiceWrite(RuleChoice):
    """A choice as a person writes it, which overrules something."""

    model_config = ConfigDict(json_schema_extra=_overrules_something)


class FetchStatus(BaseModel):
    """What the last fetch this engine ran came to."""

    state: FetchState
    at: datetime
    detail: str = ""
    branch: str | None = None
    pr_url: str | None = None
    stops: list[str] = Field(
        default_factory=list,
        description="The names of the running rules a held fetch would stop",
    )
    stops_titles: dict[str, str] = Field(
        default_factory=dict, description="The title of each rule in stops, by its name"
    )
    stops_hash: str = Field(
        default="", description="What a sync sends back to let a held fetch stop them"
    )


class SyncRequest(BaseModel):
    """What a sync may carry."""

    confirm: str = Field(default="", description="The stops_hash of the held fetch you were shown")


class FeedResponse(ReviewFields):
    """One feed, and what its last fetch brought."""

    name: str
    feed: Feed
    pack: str | None = Field(default=None, description=PACK_DESCRIPTION)
    dry_run: bool = False
    revision: str | None = Field(default=None, description="The upstream revision last fetched")
    problems: list[str] = Field(
        default_factory=list, description="What the last fetch couldn't take, and why"
    )
    last_fetch: FetchStatus | None = None
    waiting_branch: str | None = Field(
        default=None, description="The unmerged review that holds the next fetch back"
    )
    waiting_since: datetime | None = None
    sources_without_rules: dict[str, str] | None = Field(
        default=None,
        description=(
            "Each source no rule is written for, and why: events that land only there get "
            "no rules. Null where it can't be worked out"
        ),
    )


class ItemSummary(BaseModel):
    """One item of a feed."""

    id: str
    title: str
    level: str
    tags: list[str]
    labels: dict[str, str]
    dropped: bool = Field(description="Upstream no longer has it, and a person's edit keeps it")
    groups: list[str] = Field(description="The groups that ask for it")
    off: bool = Field(description="A person runs it nowhere")
    edited: bool = Field(description="A person's text runs in place of upstream's")


class ItemRun(BaseModel):
    """What one org does with an item on one source, as main has it."""

    model_config = ConfigDict(from_attributes=True)

    source: str
    org: str
    state: str = Field(description="running, paused, noisy, unmeasured or stopped")
    matches: int | None = Field(description="The most it matched in a day, over the feed's limit")
    limit: int = Field(description="The most matches a day the org accepts from it")
    detail: str = Field(description="Why it couldn't be measured")


class ItemDetail(ItemSummary):
    """One item with its text."""

    author: str
    body: str
    path: str
    link: str
    runs: list[ItemRun] = Field(
        description="Each source and org it was tried for. One not here has no trial yet, or the item is off"
    )


class ChoiceResponse(ReviewFields):
    """Where a person overrules the engine on one item."""

    feed: str
    item: str
    choice: RuleChoice
    dry_run: bool = False


def _feed(gc: GitCrud, name: str, orgs: frozenset[str] | None = None) -> Feed:
    """The feed *name*, for a caller bound to *orgs* or, at None, to none.

    Raises:
        ProblemError: 404 where there is none, 409 where its file can't be read.
    """
    try:
        return read(gc, FEEDS, name, Feed)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"There is no feed {name!r}", code="not_found") from exc
    except BrokenFileError as exc:
        raise unreadable(exc, orgs) from exc


def _no_item(name: str, item: str) -> ProblemError:
    return ProblemError(404, f"Feed {name!r} has no item {item!r}", code="not_found")


def _item(gc: GitCrud, name: str, item: str, orgs: frozenset[str] | None = None) -> CatalogueItem:
    """The item *item* of the feed *name*, for a caller bound to *orgs* or, at None, to none.

    Raises:
        ProblemError: 404 where there is none, 409 where its file can't be read.
    """
    _feed(gc, name, orgs)
    if item_id_problem(item) is not None:
        raise _no_item(name, item)
    try:
        held = read(gc, CATALOGUE, item_name(name, item), CatalogueItem)
    except ResourceNotFoundError as exc:
        raise _no_item(name, item) from exc
    except BrokenFileError as exc:
        raise unreadable(exc, orgs) from exc
    # Groups ask by the id and labels in the file, choices by the id in the URL.
    if held.id != item:
        reason = f"it declares the id {held.id!r}"
        raise unreadable(BrokenFileError(CATALOGUE, item_name(name, item), reason), orgs)
    return held


def _feed_response(gc: GitCrud, name: str, feed: Feed, *, dry_run: bool = False) -> FeedResponse:
    try:
        record = read(gc, CATALOGUE, item_name(name, FETCH_RECORD), FetchRecord)
    except ResourceNotFoundError, BrokenFileError:
        record = None
    return _response(name, feed, record, dry_run=dry_run)


def _response(
    name: str,
    feed: Feed,
    record: FetchRecord | None,
    *,
    pack: str | None = None,
    dry_run: bool = False,
) -> FeedResponse:
    return FeedResponse(
        name=name,
        feed=feed,
        pack=pack,
        dry_run=dry_run,
        revision=record.revision if record is not None else None,
        problems=record.problems if record is not None else [],
    )


def _sources_without_rules(request: Request) -> dict[str, str] | None:
    rule_pass = getattr(request.app.state, "rule_pass", None)
    if rule_pass is None:
        return None
    try:
        return rule_pass.without_rules()
    except PassStoppedError as exc:
        logger.warning("The sources of rule feeds can't be read", reason=str(exc))
        return None


def _with_fetches(request: Request, gc: GitCrud, rows: list[FeedResponse]) -> BranchHeads | None:
    """Add to *rows* what this engine last fetched, each one's review and the sources.

    Returns:
        The branches looked at for reviews, None where none were.
    """
    fetcher = getattr(request.app.state, "feed_fetcher", None)
    state = request.app.state
    posture = WritePosture.from_settings(state.settings, forge=getattr(state, "forge", None))
    without = _sources_without_rules(request) if rows else None
    heads = gc.repo.listed_branch_heads() if rows and posture.holds_for_review else None
    deadline = Deadline(state.settings.gitops.read.timeout_seconds)
    for row in rows:
        row.sources_without_rules = without
        if fetcher is not None and (tried := fetcher.last(row.name)) is not None:
            found = asdict(tried.result)
            row.last_fetch = FetchStatus.model_validate(found | {"at": tried.at})
        if heads is None:
            continue
        waiting = review_waiting(gc, row.name, heads, posture.forge, deadline)
        if waiting is not None:
            row.waiting_branch = waiting[0]
            row.waiting_since = datetime.fromtimestamp(waiting[1], UTC)
    return heads


@router.get(
    "",
    response_model=Listed[FeedResponse],
    responses=NOT_CONFIGURED,
    dependencies=[Depends(require_platform_action(_FEEDS_READ))],
)
def list_feeds(user: CurrentUser, request: Request, query: ListParams) -> Listed[FeedResponse]:
    """List every feed."""
    gc = deploy_repo(request)
    told = orgs_told_of_packs(request, user)
    with gc.reading():
        feed_files, pack_owners = take_feed_files(gc), take_pack_owners(gc, told)
    found, owners = feed_files(), pack_owners()
    rows = [
        _response(name, feed, found.fetched.get(name), pack=owners.get((FEEDS, name)))
        for name, feed in sorted(found.feeds.items())
    ]
    page = listed_page(rows, query, found, f"{FEEDS}/")
    heads = _with_fetches(request, gc, page.items)
    left = [*listed_apart(gc, RULES)[1], *listed_apart(gc, HUNTS)[1]]
    if heads is not None:
        left += unusable_branches(gc, heads)
    page.unreachable = sorted([*page.unreachable, *left])
    return page


@router.get(
    "/{name}",
    response_model=FeedResponse,
    responses={
        404: {"description": "No such feed"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_platform_action(_FEEDS_READ))],
)
def get_feed(
    name: FeedName, user: CurrentUser, request: Request, response: Response
) -> FeedResponse:
    """Read one feed. Its ``ETag`` is the ``If-Match`` a change takes."""
    gc = deploy_repo(request)
    told = orgs_told_of_packs(request, user)
    with gc.reading():
        feed = _feed(gc, name)
        response.headers["ETag"] = f'"{doc_etag(gc.get(FEEDS, name))}"'
        found = _feed_response(gc, name, feed)
        pack_owners = take_pack_owners(gc, told)
    found.pack = pack_owners().get((FEEDS, name))
    _with_fetches(request, gc, [found])
    return found


@router.put(
    "/{name}",
    response_model=FeedResponse,
    responses={
        **to_review(FeedResponse),
        409: {
            "description": (
                "A feed of the name, in any case, is there or in review (code name_taken), "
                f"or {UNREADABLE}"
            )
        },
        422: {"description": "A feed type the engine has no reader for, or a place it won't read"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_FEEDS_WRITE))],
)
def apply_feed(
    name: FeedName,
    body: Feed,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> FeedResponse:
    """Create a feed, or replace it."""
    gc = deploy_repo(request)
    doc = body.to_doc()
    told = orgs_told_of_packs(request, user)

    def attempt() -> tuple[FeedResponse, str, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, FEEDS, name)
            result = _feed_response(gc, name, body, dry_run=dry_run)
            pack_owners = take_pack_owners(gc, told)
        result.pack = pack_owners().get((FEEDS, name))
        preconditions.check(doc_etag(current))
        refuse_unknown_type(request, body.type)
        if current is None and name.casefold() in {held.casefold() for held in gc.list(FEEDS)}:
            raise ProblemError(409, f"A feed already has the name {name!r}", code="name_taken")
        check_reach(body, request.app.state.settings)
        if dry_run or doc_etag(doc) == doc_etag(current):
            return result, "", None
        return (
            result,
            "updated" if current else "created",
            commit(
                request,
                user,
                role=_FEEDS_WRITE,
                scope=name,
                summary="set the feed" if current else "add the feed",
                writes=[(FEEDS, name, doc)],
                head=head,
                create_only=current is None,
            ),
        )

    result, change, outcome = gc.retry_on_conflict(attempt)
    response.headers["ETag"] = f'"{doc_etag(doc)}"'
    if outcome is None:
        return result
    audit_resource_change(user.user_id, "feed", name, change, review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


@router.delete(
    "/{name}",
    response_model=FeedResponse,
    responses={
        **to_review(FeedResponse),
        404: {"description": "No such feed"},
        409: {"description": f"A rule group names it (code feed_in_use), or {UNREADABLE}"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_FEEDS_WRITE))],
)
def remove_feed(
    name: FeedName,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> FeedResponse:
    """Remove a feed with its items and choices. Its rules go on the engine's next pass."""
    gc = deploy_repo(request)
    told = orgs_told_of_packs(request, user)

    def attempt() -> tuple[FeedResponse, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, FEEDS, name)
            feed = _feed(gc, name)
            files = read_feed_files(gc)
            going = feed_files(gc, name)
            result = _feed_response(gc, name, feed, dry_run=dry_run)
            pack_owners = take_pack_owners(gc, told)
        result.pack = pack_owners().get((FEEDS, name))
        preconditions.check(doc_etag(current))
        broken = [error.path for error in files.broken if error.path.startswith(f"{GROUPS}/")]
        if broken:
            raise ProblemError(
                409, f"Fix {', '.join(broken)} first: it may name this feed", code="file_unreadable"
            )
        used = sorted(group for group, doc in files.groups.items() if doc.feed == name)
        if used:
            raise ProblemError(
                409,
                f"Rule groups {', '.join(used)} take rules from this feed",
                code="feed_in_use",
                objects=[f"{GROUPS}/{group}" for group in used],
            )
        if dry_run:
            return result, None
        return result, commit(
            request,
            user,
            role=_FEEDS_WRITE,
            scope=name,
            summary="remove the feed",
            deletions=going,
            head=head,
        )

    result, outcome = gc.retry_on_conflict(attempt)
    if outcome is None:
        return result
    audit_resource_change(user.user_id, "feed", name, "deleted", review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


async def _sync(
    fetcher: FeedFetcher, name: str, actor: str, confirm: str, dry_run: bool, *, task: Any
) -> dict[str, Any]:
    result = await run_blocking(fetcher.fetch, name, actor=actor, confirm=confirm, dry_run=dry_run)
    if not dry_run:
        audit_resource_change(actor, "feed", name, "synced", {"state": str(result.state)})
    if result.state is FetchState.FAILED:
        raise FeedSyncError(result.detail)
    return asdict(result)


@router.post(
    "/{name}/sync",
    status_code=202,
    response_model=TaskOperation,
    responses={
        **ACCEPTED_RESPONSES,
        404: {"description": "No such feed"},
        409: {"description": f"The feed is switched off (code feed_off), or {UNREADABLE}"},
        503: {
            "description": "No deploy repo, or this engine runs no fetches (code not_configured)"
        },
    },
    dependencies=[Depends(require_platform_action(_FEEDS_WRITE))],
)
async def sync_feed(
    name: FeedName,
    user: CurrentUser,
    request: Request,
    response: Response,
    dry_run: DryRun,
    body: SyncRequest | None = None,
) -> TaskOperation:
    """Fetch a feed now. A fetch held for a large removal goes through with its ``stops_hash``."""
    gc = deploy_repo(request)
    feed = await run_blocking(_feed, gc, name)
    if not feed.enabled:
        raise ProblemError(409, f"Feed {name!r} is switched off", code="feed_off")
    fetcher = getattr(request.app.state, "feed_fetcher", None)
    if fetcher is None:
        raise ProblemError(503, "This engine runs no fetches", code="not_configured")
    confirm = body.confirm if body is not None else ""
    info = request.app.state.task_manager.submit(
        "feed:sync",
        _sync,
        fetcher,
        name,
        user.user_id,
        confirm,
        dry_run,
        reportable=(FeedSyncError,),
    )
    return accept_task(response, info)


def _summary(
    item: CatalogueItem, feed: str, groups: dict[str, RuleGroup], choice: RuleChoice | None
) -> ItemSummary:
    asked = sorted(
        name
        for name, group in groups.items()
        if group.feed == feed and group.asks_for(item.id, item.labels)
    )
    return ItemSummary(
        id=item.id,
        title=item.title,
        level=item.level,
        tags=item.tags,
        labels=item.labels,
        dropped=item.dropped,
        groups=asked,
        off=choice is not None and choice.off,
        edited=choice is not None and choice.edit is not None,
    )


@router.get(
    "/{name}/items",
    response_model=Listed[ItemSummary],
    responses={
        404: {"description": "No such feed"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_own_org_action(_GROUPS_READ))],
)
def list_items(
    name: FeedName, user: CurrentUser, request: Request, query: ListParams
) -> Listed[ItemSummary]:
    """List the items fetched from a feed. A caller bound to orgs sees those their groups ask for."""
    gc = deploy_repo(request)
    orgs = visible_orgs(request, user, _GROUPS_READ)
    with gc.reading():
        _feed(gc, name, orgs)
        feed_files = take_feed_files(gc)
    files = feed_files()
    groups = visible_groups(files.groups, orgs)
    rows = [
        _summary(item, name, groups, files.choices.get((name, item_id)))
        for item_id, item in sorted(files.items.get(name, {}).items())
    ]
    return listed_page(
        [row for row in rows if orgs is None or row.groups],
        query,
        files,
        f"{CATALOGUE}/{name}/",
        f"{CHOICES}/{name}/",
        f"{GROUPS}/",
        orgs=orgs,
    )


def _seen_item(
    gc: GitCrud, name: str, item: str, orgs: frozenset[str] | None
) -> tuple[CatalogueItem, ItemSummary, FeedFiles, Callable[[], HuntEntries]]:
    """The item *item* of the feed *name*, where a caller bound to *orgs* sees it, and the files.

    The hunts come of the same revision, unparsed. Call it outside :meth:`GitCrud.reading`.

    Raises:
        ProblemError: 404 where there is none, or no group of theirs asks for it.
    """
    with gc.reading():
        held = _item(gc, name, item, orgs)
        feed_files, hunt_files = take_feed_files(gc), take_hunt_entries(gc)
    files = feed_files()
    groups = visible_groups(files.groups, orgs)
    summary = _summary(held, name, groups, files.choices.get((name, item)))
    if orgs is not None and not summary.groups:
        raise _no_item(name, item)
    return held, summary, files, hunt_files


@router.get(
    "/{name}/items/{item}",
    response_model=ItemDetail,
    responses={
        404: {"description": "No such feed or item"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_own_org_action(_GROUPS_READ))],
)
def get_item(name: FeedName, item: _ItemId, user: CurrentUser, request: Request) -> ItemDetail:
    """Read one item, its text included."""
    gc = deploy_repo(request)
    orgs = visible_orgs(request, user, _GROUPS_READ)
    held, summary, files, hunt_files = _seen_item(gc, name, item, orgs)
    runs = item_runs(files, hunt_files(), name, item, orgs)
    return ItemDetail(
        **summary.model_dump(),
        author=held.author,
        body=held.body,
        path=held.path,
        link=held.link,
        runs=[ItemRun.model_validate(run) for run in runs],
    )


def _choice(
    gc: GitCrud, name: str, item: str, orgs: frozenset[str] | None = None
) -> RuleChoice | None:
    try:
        return read(gc, CHOICES, item_name(name, item), RuleChoice)
    except ResourceNotFoundError:
        return None
    except BrokenFileError as exc:
        raise unreadable(exc, orgs) from exc


def _held_to(choice: RuleChoice, orgs: frozenset[str] | None) -> RuleChoice:
    """*choice* with only the orgs a caller bound to orgs may see."""
    if orgs is None:
        return choice
    others = {org for held in choice.sources.values() for org in held} - orgs
    for org in others:
        choice = choice.without_org(org)
    return choice


@router.get(
    "/{name}/items/{item}/choice",
    response_model=ChoiceResponse,
    responses={
        404: {"description": "No such item, or nothing overrules it"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_own_org_action(_GROUPS_READ))],
)
def get_choice(
    name: FeedName, item: _ItemId, user: CurrentUser, request: Request, response: Response
) -> ChoiceResponse:
    """Read where a person overrules the engine on an item. Its ``ETag`` is a change's ``If-Match``.

    A caller bound to orgs sees the choice for theirs, without an ``ETag``.
    """
    gc = deploy_repo(request)
    orgs = visible_orgs(request, user, _GROUPS_READ)
    _seen_item(gc, name, item, orgs)
    with gc.reading():
        choice = _choice(gc, name, item, orgs)
        shown = _held_to(choice, orgs) if choice is not None else None
        if shown is None or shown.empty:
            raise ProblemError(404, "Nothing overrules this item", code="not_found")
        if orgs is None:
            response.headers["ETag"] = f'"{doc_etag(gc.get(CHOICES, item_name(name, item)))}"'
    return ChoiceResponse(feed=name, item=item, choice=shown)


def _refuse_unknown_sources(sources: Iterable[str]) -> None:
    known = {source.source for source in get_source_registry().get_all_sources()}
    if unknown := sorted(set(sources) - known):
        raise ProblemError(422, f"Not a source: {', '.join(unknown)}", code="unknown_source")


@router.put(
    "/{name}/items/{item}/choice",
    response_model=ChoiceResponse,
    responses={
        **to_review(ChoiceResponse),
        404: {"description": "No such feed or item"},
        409: {
            "description": (
                f"Its first choice is there or in review (code name_taken), or {UNREADABLE}"
            )
        },
        422: {"description": "It overrules nothing, or names an unknown source or org"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_GROUPS_WRITE))],
)
def apply_choice(
    name: FeedName,
    item: _ItemId,
    body: RuleChoiceWrite,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> ChoiceResponse:
    """Overrule the engine on an item: turn it off, edit it, or set an org's limit or stop."""
    gc = deploy_repo(request)
    target = item_name(name, item)
    doc = body.to_doc()

    def attempt() -> tuple[str, WriteOutcome | None]:
        with gc.reading():
            _item(gc, name, item)
            current, head = doc_at_head(gc, CHOICES, target)
        preconditions.check(doc_etag(current))
        if body.empty:
            raise ProblemError(
                422, "It overrules nothing: delete the choice instead", code="empty_choice"
            )
        _refuse_unknown_sources(body.sources)
        refuse_unknown_orgs(request, [org for held in body.sources.values() for org in held])
        if dry_run or doc_etag(doc) == doc_etag(current):
            return "", None
        return "updated" if current else "created", commit(
            request,
            user,
            role=_GROUPS_WRITE,
            scope=name,
            summary=f"overrule {item}",
            writes=[(CHOICES, target, doc)],
            head=head,
            create_only=current is None,
        )

    change, outcome = gc.retry_on_conflict(attempt)
    result = ChoiceResponse(feed=name, item=item, choice=body, dry_run=dry_run)
    response.headers["ETag"] = f'"{doc_etag(doc)}"'
    if outcome is None:
        return result
    _audit_choice(user.user_id, target, change, review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


@router.delete(
    "/{name}/items/{item}/choice",
    response_model=ChoiceResponse,
    responses={
        **to_review(ChoiceResponse),
        404: {"description": "Nothing overrules this item"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_GROUPS_WRITE))],
)
def remove_choice(
    name: FeedName,
    item: _ItemId,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> ChoiceResponse:
    """Stop overruling the engine on an item."""
    gc = deploy_repo(request)
    target = item_name(name, item)

    def attempt() -> tuple[RuleChoice, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, CHOICES, target)
            if current is None:
                raise ProblemError(404, "Nothing overrules this item", code="not_found")
            choice = _choice(gc, name, item) or RuleChoice()
        preconditions.check(doc_etag(current))
        if dry_run:
            return choice, None
        return choice, commit(
            request,
            user,
            role=_GROUPS_WRITE,
            scope=name,
            summary=f"stop overruling {item}",
            deletions=[(CHOICES, target)],
            head=head,
        )

    choice, outcome = gc.retry_on_conflict(attempt)
    result = ChoiceResponse(feed=name, item=item, choice=choice, dry_run=dry_run)
    if outcome is None:
        return result
    _audit_choice(user.user_id, target, "deleted", review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


def _audit_choice(actor: str, target: str, change: str, details: dict[str, Any] | None) -> None:
    audit_resource_change(actor, "rule_choice", target, change, details)
