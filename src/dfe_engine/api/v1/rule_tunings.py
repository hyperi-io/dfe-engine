#  Project:      dfe-engine
#  File:         api/v1/rule_tunings.py
#  Purpose:      What a person leaves out of the rules a feed writes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rule tunings router.

GET    /api/v1/rule-tunings           -> Every tuning
GET    /api/v1/rule-tunings/{name}    -> One tuning
PUT    /api/v1/rule-tunings/{name}    -> Create or replace a tuning
DELETE /api/v1/rule-tunings/{name}    -> Remove a tuning
"""

from collections.abc import Mapping, Sequence

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from scalo.api import DryRun, ListParams, PreconditionHeaders, ProblemError

from dfe_engine.api.deps import CurrentUser, require_platform_action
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
)
from dfe_engine.api.review import ReviewFields, review_audit_detail
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.feeds.change import is_wanted, named_tunings, text_of, touching
from dfe_engine.feeds.models import CatalogueItem, FeedName, RuleTuning
from dfe_engine.feeds.store import (
    TUNINGS,
    BrokenFileError,
    FeedFiles,
    read,
    read_feed_files,
    take_feed_files,
)
from dfe_engine.feeds.types import FeedType
from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.routing import WriteOutcome

router = APIRouter(prefix="/rule-tunings", tags=["Rule tunings"], dependencies=[WRITE_TURN])

_READ = scopes_dict["rule_groups_read"]
_WRITE = scopes_dict["rule_groups_write"]

# A tuning of any rule can touch thousands.
_MOST_NAMED = 100

type _Asked = tuple[str, FeedType, CatalogueItem, str]
"""An item a group asks for: its feed, the feed's type, the item and the text it runs as."""


class TouchedRule(BaseModel):
    """A rule a tuning applies to."""

    feed: str
    id: str
    title: str


class RuleTuningResponse(ReviewFields):
    """One rule tuning, and the rules it touches."""

    name: str
    tuning: RuleTuning
    touches: list[TouchedRule] = Field(
        description=f"The first {_MOST_NAMED} rules it applies to, of those a group asks for"
    )
    touches_total: int = Field(description="How many rules it applies to")
    detail: str = Field(default="", description="Says so where it touches no rule")
    dry_run: bool = False


def _asked_for(request: Request, files: FeedFiles) -> list[_Asked]:
    """Each item a group asks for."""
    types: Mapping[str, FeedType] = getattr(request.app.state, "feed_types", {})
    found: list[_Asked] = []
    for feed, items in sorted(files.items.items()):
        groups = [group for group in files.groups.values() if group.feed == feed and group.orgs]
        held = files.feeds.get(feed)
        if held is None or (feed_type := types.get(held.type)) is None:
            continue
        for item_id, item in sorted(items.items()):
            choice = files.choices.get((feed, item_id))
            if is_wanted(item, choice) and any(
                group.asks_for(item_id, item.labels) for group in groups
            ):
                found.append((feed, feed_type, item, text_of(item, choice)))
    return found


def _answer(
    name: str, tuning: RuleTuning, asked: Sequence[_Asked], *, dry_run: bool = False
) -> RuleTuningResponse:
    """The tuning with the rules of *asked* it touches."""
    held = named_tunings({name: tuning})
    touched = []
    for feed, feed_type, item, text in asked:
        try:
            applies = touching(feed_type, held, item, text)
        except Exception:  # noqa: S112, RUF100 - an edit nothing can read makes no rule
            continue
        if applies:
            touched.append(TouchedRule(feed=feed, id=item.id, title=item.title))
    return RuleTuningResponse(
        name=name,
        tuning=tuning,
        touches=touched[:_MOST_NAMED],
        touches_total=len(touched),
        detail="" if touched else "It touches no rule that a rule group asks for now",
        dry_run=dry_run,
    )


def _tuning(gc: GitCrud, name: str) -> RuleTuning:
    try:
        return read(gc, TUNINGS, name, RuleTuning)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"There is no rule tuning {name!r}", code="not_found") from exc
    except BrokenFileError as exc:
        raise unreadable(exc, None) from exc


@router.get(
    "",
    response_model=Listed[RuleTuningResponse],
    responses=NOT_CONFIGURED,
    dependencies=[Depends(require_platform_action(_READ))],
)
def list_tunings(request: Request, query: ListParams) -> Listed[RuleTuningResponse]:
    """List the rule tunings, each with the rules it touches."""
    files = read_feed_files(deploy_repo(request))
    asked = _asked_for(request, files) if files.tunings else []
    rows = [_answer(name, held, asked) for name, held in sorted(files.tunings.items())]
    return listed_page(rows, query, files, f"{TUNINGS}/")


@router.get(
    "/{name}",
    response_model=RuleTuningResponse,
    responses={
        404: {"description": "No such rule tuning"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **NOT_CONFIGURED,
    },
    dependencies=[Depends(require_platform_action(_READ))],
)
def get_tuning(name: FeedName, request: Request, response: Response) -> RuleTuningResponse:
    """Read one rule tuning. Its ``ETag`` is the ``If-Match`` a change takes."""
    gc = deploy_repo(request)
    with gc.reading():
        tuning = _tuning(gc, name)
        etag = doc_etag(gc.get(TUNINGS, name))
        feed_files = take_feed_files(gc)
    response.headers["ETag"] = f'"{etag}"'
    return _answer(name, tuning, _asked_for(request, feed_files()))


@router.put(
    "/{name}",
    response_model=RuleTuningResponse,
    responses={
        **to_review(RuleTuningResponse),
        409: {
            "description": (
                "A tuning of the name, in any case, is there or in review (code name_taken), "
                f"or {UNREADABLE}"
            )
        },
        422: {"description": "It isn't a Sigma Filter, or tests what no hunt can"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_WRITE))],
)
def apply_tuning(
    name: FeedName,
    body: RuleTuning,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> RuleTuningResponse:
    """Create a rule tuning, or replace it. It applies to every org that runs the rules."""
    gc = deploy_repo(request)
    doc = body.to_doc()

    def attempt() -> tuple[str, WriteOutcome | None]:
        current, head = doc_at_head(gc, TUNINGS, name)
        preconditions.check(doc_etag(current))
        if current is None and name.casefold() in {held.casefold() for held in gc.list(TUNINGS)}:
            raise ProblemError(409, f"A tuning already has the name {name!r}", code="name_taken")
        if dry_run or doc == current:
            return "", None
        return "updated" if current else "created", commit(
            request,
            user,
            role=_WRITE,
            scope=name,
            summary="set the rule tuning" if current else "add the rule tuning",
            writes=[(TUNINGS, name, doc)],
            head=head,
            create_only=current is None,
        )

    change, outcome = gc.retry_on_conflict(attempt)
    asked = _asked_for(request, read_feed_files(gc))
    result = _answer(name, body, asked, dry_run=dry_run)
    response.headers["ETag"] = f'"{doc_etag(doc)}"'
    if outcome is None:
        return result
    audit_resource_change(user.user_id, "rule_tuning", name, change, review_audit_detail(outcome))
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result


@router.delete(
    "/{name}",
    response_model=RuleTuningResponse,
    responses={
        **to_review(RuleTuningResponse),
        404: {"description": "No such rule tuning"},
        409: {"description": f"Refused: {UNREADABLE}"},
        **CONDITIONAL,
    },
    dependencies=[Depends(require_platform_action(_WRITE))],
)
def remove_tuning(
    name: FeedName,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> RuleTuningResponse:
    """Remove a rule tuning. The answer names the rules it applied to."""
    gc = deploy_repo(request)

    def attempt() -> tuple[RuleTuning, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, TUNINGS, name)
            tuning = _tuning(gc, name)
        preconditions.check(doc_etag(current))
        if dry_run:
            return tuning, None
        return tuning, commit(
            request,
            user,
            role=_WRITE,
            scope=name,
            summary="remove the rule tuning",
            deletions=[(TUNINGS, name)],
            head=head,
        )

    tuning, outcome = gc.retry_on_conflict(attempt)
    asked = _asked_for(request, read_feed_files(gc))
    result = _answer(name, tuning, asked, dry_run=dry_run)
    if outcome is None:
        return result
    audit_resource_change(
        user.user_id, "rule_tuning", name, "deleted", review_audit_detail(outcome)
    )
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result
