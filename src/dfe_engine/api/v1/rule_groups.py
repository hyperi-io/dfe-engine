#  Project:      dfe-engine
#  File:         api/v1/rule_groups.py
#  Purpose:      Which items of a feed run, and for which orgs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rule groups router.

GET    /api/v1/rule-groups           -> Every group
GET    /api/v1/rule-groups/{name}    -> One group
PUT    /api/v1/rule-groups/{name}    -> Create or replace a group
DELETE /api/v1/rule-groups/{name}    -> Remove a group
POST   /api/v1/rule-groups/preview   -> The items a group asks for, writing nothing
GET    /api/v1/rule-decisions        -> What isn't running, and why
"""

from dataclasses import replace

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from scalo.api import (
    DryRun,
    ListParams,
    Page,
    PreconditionHeaders,
    ProblemError,
    paginate,
    scalo_extra,
)

from dfe_engine.api.deps import (
    CurrentUser,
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
    request_pass,
    to_review,
    unreadable,
    visible_groups,
    visible_orgs,
)
from dfe_engine.api.pack_owners import PACK_DESCRIPTION, orgs_told_of_packs, take_pack_owners
from dfe_engine.api.review import ReviewFields, review_audit_detail
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.feeds.change import Decision
from dfe_engine.feeds.models import Feed, FeedName, OrgName, RuleGroup
from dfe_engine.feeds.rule_pass import FeedsLoadingError, PassStoppedError
from dfe_engine.feeds.states import (
    HuntEntries,
    group_counts,
    limit_of,
    take_hunt_entries,
)
from dfe_engine.feeds.store import (
    CATALOGUE,
    FEEDS,
    GROUPS,
    BrokenFileError,
    FeedFiles,
    read,
    read_feed_files,
    take_feed_files,
)
from dfe_engine.feeds.trial import TrialUnavailableError
from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.routing import WriteOutcome

router = APIRouter(prefix="/rule-groups", tags=["Rule groups"], dependencies=[WRITE_TURN])

_READ = scopes_dict["rule_groups_read"]
_WRITE = scopes_dict["rule_groups_write"]

decisions_router = APIRouter(prefix="/rule-decisions", tags=["Rule groups"])


class RuleGroupWrite(RuleGroup):
    """A group as a person writes it, which names at least one org."""

    orgs: list[OrgName] = Field(min_length=1, description="The orgs they run for")


class RuleGroupCounts(BaseModel):
    """How many of a group's items run, as main has them."""

    model_config = ConfigDict(from_attributes=True)

    items: int = Field(description="The items it asks for")
    running: int = Field(description="Those that run for one of its orgs or more")
    held: int = Field(description="Those tried, that none of its orgs runs")
    idle: int = Field(description="Those turned off, not tried yet or taken by no source")
    to_decide: int | None = Field(
        description=(
            "Those a person has to decide on for one of its orgs or more: noisy, unmeasured, "
            "version_waiting or name_taken in /rule-decisions. Each is in running, held or "
            "idle as well. It is the last count worked out, so it can be behind a recent edit. "
            "Null until one is worked out, and from when a change is seen until the new one is"
        )
    )


class RuleGroupResponse(ReviewFields):
    """One rule group."""

    name: str
    group: RuleGroup
    pack: str | None = Field(default=None, description=PACK_DESCRIPTION)
    counts: RuleGroupCounts | None = Field(default=None, description="Given on a read alone")
    dry_run: bool = False


class RuleGroupItem(BaseModel):
    """One item a group asks for."""

    id: str
    title: str
    level: str
    also_in: list[str] = Field(description="Other feeds that hold this item")


class RuleGroupPreview(BaseModel):
    """What a group asks for."""

    items: list[RuleGroupItem]
    not_fetched: list[str] = Field(description="Ids include names that the feed doesn't hold")
    unreachable: list[str] = Field(
        default_factory=list,
        description="Catalogue files that can't be read, so their items are missing here",
    )


def _group(gc: GitCrud, name: str, orgs: frozenset[str] | None = None) -> RuleGroup:
    try:
        return read(gc, GROUPS, name, RuleGroup)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"There is no rule group {name!r}", code="not_found") from exc
    except BrokenFileError as exc:
        raise unreadable(exc, orgs) from exc


def _require_feed(gc: GitCrud, name: str) -> None:
    try:
        read(gc, FEEDS, name, Feed)
    except ResourceNotFoundError as exc:
        raise ProblemError(422, f"There is no feed {name!r}", code="unknown_feed") from exc
    except BrokenFileError as exc:
        raise unreadable(exc, None) from exc


def _shown(group: RuleGroup, orgs: frozenset[str] | None) -> RuleGroup:
    """*group* naming only the orgs a caller bound to orgs may see."""
    if orgs is None:
        return group
    return group.model_copy(update={"orgs": [org for org in group.orgs if org in orgs]})


def _decisions_soon(request: Request) -> tuple[Decision, ...] | None:
    rule_pass = getattr(request.app.state, "rule_pass", None)
    return None if rule_pass is None else rule_pass.decisions_soon()


def _counted(
    name: str,
    group: RuleGroup,
    files: FeedFiles,
    entries: HuntEntries,
    decisions: tuple[Decision, ...] | None,
    pack: str | None,
) -> RuleGroupResponse:
    """The group as a read gives it, counted for the orgs it still names."""
    counted = group_counts(files, entries, decisions, group, group.orgs)
    counts = RuleGroupCounts.model_validate(counted)
    return RuleGroupResponse(name=name, group=group, pack=pack, counts=counts)


@router.get(
    "",
    response_model=Listed[RuleGroupResponse],
    responses=NOT_CONFIGURED,
    dependencies=[Depends(require_own_org_action(_READ))],
)
def list_groups(
    user: CurrentUser, request: Request, query: ListParams
) -> Listed[RuleGroupResponse]:
    """List the rule groups. A caller bound to orgs sees those naming one of theirs."""
    gc = deploy_repo(request)
    orgs = visible_orgs(request, user, _READ)
    told = orgs_told_of_packs(request, user)
    with gc.reading():
        feed_files, hunt_files = take_feed_files(gc), take_hunt_entries(gc)
        pack_owners = take_pack_owners(gc, told)
    found, entries, owners = feed_files(), hunt_files(), pack_owners()
    decisions = _decisions_soon(request) if found.groups else None
    rows = [
        _counted(name, _shown(group, orgs), found, entries, decisions, owners.get((GROUPS, name)))
        for name, group in sorted(visible_groups(found.groups, orgs).items())
    ]
    return listed_page(rows, query, found, f"{GROUPS}/", orgs=orgs)


@router.get(
    "/{name}",
    response_model=RuleGroupResponse,
    responses={
        404: {"description": "No such rule group"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_own_org_action(_READ))],
)
def get_group(
    name: FeedName, user: CurrentUser, request: Request, response: Response
) -> RuleGroupResponse:
    """Read one rule group. Its ``ETag`` is the ``If-Match`` a change takes.

    A caller bound to orgs sees the group with only theirs named, without an ``ETag``.
    """
    gc = deploy_repo(request)
    orgs = visible_orgs(request, user, _READ)
    told = orgs_told_of_packs(request, user)
    with gc.reading():
        group = _group(gc, name, orgs)
        etag = doc_etag(gc.get(GROUPS, name))
        feed_files, hunt_files = take_feed_files(gc), take_hunt_entries(gc)
        pack_owners = take_pack_owners(gc, told)
    files, entries = feed_files(), hunt_files()
    if orgs is not None and not orgs & set(group.orgs):
        raise ProblemError(404, f"There is no rule group {name!r}", code="not_found")
    if orgs is None:
        response.headers["ETag"] = f'"{etag}"'
    pack = pack_owners().get((GROUPS, name))
    return _counted(name, _shown(group, orgs), files, entries, _decisions_soon(request), pack)


@router.put(
    "/{name}",
    response_model=RuleGroupResponse,
    responses={
        **to_review(RuleGroupResponse),
        409: {
            "description": (
                "A group of the name, in any case, is there or in review (code name_taken), "
                f"or {UNREADABLE}"
            )
        },
        422: {"description": "It names no org, an unknown org or an unknown feed"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_WRITE))],
)
def apply_group(
    name: FeedName,
    body: RuleGroupWrite,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> RuleGroupResponse:
    """Create a rule group, or replace it."""
    gc = deploy_repo(request)
    doc = body.to_doc()
    told = orgs_told_of_packs(request, user)

    def attempt() -> tuple[RuleGroupResponse, str, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, GROUPS, name)
            pack_owners = take_pack_owners(gc, told)
        pack = pack_owners().get((GROUPS, name))
        result = RuleGroupResponse(name=name, group=body, pack=pack, dry_run=dry_run)
        preconditions.check(doc_etag(current))
        refuse_unknown_orgs(request, body.orgs)
        _require_feed(gc, body.feed)
        if current is None and name.casefold() in {held.casefold() for held in gc.list(GROUPS)}:
            raise ProblemError(409, f"A group already has the name {name!r}", code="name_taken")
        if dry_run or doc_etag(doc) == doc_etag(current):
            return result, "", None
        return (
            result,
            "updated" if current else "created",
            commit(
                request,
                user,
                role=_WRITE,
                scope=name,
                summary="set the rule group" if current else "add the rule group",
                writes=[(GROUPS, name, doc)],
                head=head,
                create_only=current is None,
            ),
        )

    result, change, outcome = gc.retry_on_conflict(attempt)
    response.headers["ETag"] = f'"{doc_etag(doc)}"'
    if outcome is None:
        return result
    audit_resource_change(user.user_id, "rule_group", name, change, review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


@router.delete(
    "/{name}",
    response_model=RuleGroupResponse,
    responses={
        **to_review(RuleGroupResponse),
        404: {"description": "No such rule group"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_WRITE))],
)
def remove_group(
    name: FeedName,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> RuleGroupResponse:
    """Remove a rule group. Rules nothing else asks for go on the engine's next pass."""
    gc = deploy_repo(request)
    told = orgs_told_of_packs(request, user)

    def attempt() -> tuple[RuleGroupResponse, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, GROUPS, name)
            group = _group(gc, name)
            pack_owners = take_pack_owners(gc, told)
        pack = pack_owners().get((GROUPS, name))
        result = RuleGroupResponse(name=name, group=group, pack=pack, dry_run=dry_run)
        preconditions.check(doc_etag(current))
        if dry_run:
            return result, None
        return result, commit(
            request,
            user,
            role=_WRITE,
            scope=name,
            summary="remove the rule group",
            deletions=[(GROUPS, name)],
            head=head,
        )

    result, outcome = gc.retry_on_conflict(attempt)
    if outcome is None:
        return result
    audit_resource_change(user.user_id, "rule_group", name, "deleted", review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


@router.post(
    "/preview",
    response_model=RuleGroupPreview,
    responses={
        409: {"description": f"Refused: {UNREADABLE}"},
        422: {"description": "It names an unknown feed"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_platform_action(_READ))],
    openapi_extra=scalo_extra(read_only=True),
)
def preview_group(body: RuleGroup, request: Request) -> RuleGroupPreview:
    """List the items a group would ask for. Nothing is written or tried."""
    gc = deploy_repo(request)
    with gc.reading():
        _require_feed(gc, body.feed)
        feed_files = take_feed_files(gc)
    files = feed_files()
    held = files.items.get(body.feed, {})
    others = {feed: items for feed, items in files.items.items() if feed != body.feed}
    left = [*(e.path for e in files.broken), *files.skipped]
    unread = sorted(path for path in left if path.startswith(f"{CATALOGUE}/"))
    # A file that is left out is in unreachable, not missing from the feed.
    broken_ids = {
        path.rsplit("/", 1)[-1] for path in unread if path.startswith(f"{CATALOGUE}/{body.feed}/")
    }
    asked = [item for _, item in sorted(held.items()) if body.asks_for(item.id, item.labels)]
    return RuleGroupPreview(
        items=[
            RuleGroupItem(
                id=item.id,
                title=item.title,
                level=item.level,
                also_in=sorted(feed for feed, items in others.items() if item.id in items),
            )
            for item in asked
        ],
        not_fetched=sorted(set(body.include) - held.keys() - broken_ids),
        unreachable=unread,
    )


class RuleDecision(BaseModel):
    """An item, or one org's use of it, that isn't running as asked."""

    state: str = Field(
        description=(
            "noisy, unmeasured, version_waiting or name_taken, which a person decides on, or "
            "waiting or rejected, which need no decision"
        )
    )
    feed: str
    item: str
    title: str = Field(default="", description="The item's title")
    level: str = Field(default="", description="The item's severity")
    source: str = ""
    org: str = ""
    matches: int | None = Field(default=None, description="The most it matched in a day")
    limit: int | None = Field(
        default=None, description="The most matches a day the org accepts from it"
    )
    detail: str = ""


def _described(decision: Decision, files: FeedFiles) -> RuleDecision:
    """*decision* with what a person judges it by."""
    row = RuleDecision.model_validate(decision, from_attributes=True)
    if (item := files.items.get(row.feed, {}).get(row.item)) is not None:
        row.title, row.level = item.title, item.level
    if row.source and row.org:
        row.limit = limit_of(files, row.feed, row.item, row.source, row.org)
    return row


@decisions_router.get(
    "",
    response_model=Page[RuleDecision],
    responses={
        409: {"description": f"Refused: {UNREADABLE}"},
        503: {
            "description": (
                "No deploy repo, or this engine runs no feeds pass (code not_configured), or "
                "ClickHouse can't be reached to count (code clickhouse_unreachable), or the "
                "rules are still loading after a restart (code feeds_loading, with Retry-After)"
            )
        },
    },
    dependencies=[Depends(require_own_org_action(_READ))],
)
def list_rule_decisions(
    user: CurrentUser, request: Request, query: ListParams
) -> Page[RuleDecision]:
    """List what isn't running as asked, worked out from main. A caller bound to orgs sees theirs.

    ``total_size`` counts every row the caller sees, those in a ``state`` that needs no
    decision included.
    """
    gc = deploy_repo(request)
    rule_pass = getattr(request.app.state, "rule_pass", None)
    if rule_pass is None:
        raise ProblemError(503, "This engine runs no feeds pass", code="not_configured")
    orgs = visible_orgs(request, user, _READ)
    try:
        found = rule_pass.decisions()
    except FeedsLoadingError as exc:
        headers = {"Retry-After": str(exc.retry_after_seconds)}
        raise ProblemError(503, str(exc), code="feeds_loading", headers=headers) from exc
    except PassStoppedError as exc:
        raise unreadable(exc, orgs) from exc
    except TrialUnavailableError as exc:
        why = str(exc) if orgs is None else "The events can't be read at present"
        raise ProblemError(503, why, code="clickhouse_unreachable") from exc
    files = read_feed_files(gc)
    if orgs is not None:
        groups = visible_groups(files.groups, orgs).values()

        def asked(feed: str, item: str) -> bool:
            held = files.items.get(feed, {}).get(item)
            return held is not None and any(
                group.feed == feed and group.asks_for(item, held.labels) for group in groups
            )

        plain = {"detail": "a rule tuning can't be used on this source", "tuning": ""}
        shown = [d for d in found if (d.org in orgs if d.org else asked(d.feed, d.item))]
        found = list(dict.fromkeys(replace(d, **plain) if d.tuning else d for d in shown))
    return paginate([_described(decision, files) for decision in found], query)
