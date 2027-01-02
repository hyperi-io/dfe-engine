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

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace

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
from dfe_engine.feeds.rule_pass import PassStoppedError, RulePass
from dfe_engine.feeds.store import (
    TUNINGS,
    BrokenFileError,
    FeedFiles,
    read,
    take_feed_files,
    take_feed_rules,
)
from dfe_engine.feeds.types import FeedType, Tuning
from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.routing import WriteOutcome

router = APIRouter(prefix="/rule-tunings", tags=["Rule tunings"], dependencies=[WRITE_TURN])

_READ = scopes_dict["rule_groups_read"]
_WRITE = scopes_dict["rule_groups_write"]

# A tuning of any rule can touch thousands.
_MOST_NAMED = 100

type _Asked = tuple[str, FeedType, CatalogueItem, set[str]]
"""An item a group asks for: its feed, the feed's type, the item, and its text now and as it runs."""

_ETAG = {"ETag": {"schema": {"type": "string"}, "description": "The tag of the tuning as sent"}}


class TouchedRule(BaseModel):
    """A rule a tuning applies to."""

    feed: str
    id: str
    title: str
    left_out: dict[str, str] = Field(
        default_factory=dict,
        description="Why its rule can't take the tuning, by source. Only a PUT works it out",
    )


class RuleTuningResponse(ReviewFields):
    """One rule tuning, and the rules it touches."""

    name: str
    tuning: RuleTuning
    touches: list[TouchedRule] = Field(
        description=f"The first {_MOST_NAMED} rules it applies to, of those a group asks for"
    )
    touches_total: int = Field(description="How many rules it applies to")
    unreachable: list[str] = Field(
        default_factory=list, description="Files that can't be read, which can hide more rules"
    )
    detail: str = Field(default="", description="Why touches is empty, or left_out isn't known")
    dry_run: bool = False


def _read_rules(request: Request, gc: GitCrud) -> tuple[FeedFiles, list[_Asked]]:
    """The files of main, and each item a group asks for."""
    with gc.reading():
        feed_files, feed_rules = take_feed_files(gc), take_feed_rules(gc)
    files, running = feed_files(), defaultdict(set)
    for rule in feed_rules():
        running[rule.feed, rule.item].add(rule.text)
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
                texts = {text_of(item, choice), *running[feed, item_id]}
                found.append((feed, feed_type, item, texts))
    return files, found


def _answer(
    name: str,
    tuning: RuleTuning,
    files: FeedFiles,
    asked: Sequence[_Asked],
    *,
    dry_run: bool = False,
    tried_by: RulePass | None = None,
) -> RuleTuningResponse:
    """The tuning with the rules of *asked* it touches, and why *tried_by* leaves it out of any."""
    held = named_tunings({name: tuning})
    total, touched, texts, detail = 0, [], [], ""
    for feed, feed_type, item, said in asked:
        applies = [text for text in sorted(said) if _touches(feed_type, held, item, text)]
        total += bool(applies)
        if applies and total <= _MOST_NAMED:
            touched.append(TouchedRule(feed=feed, id=item.id, title=item.title))
            texts += [(touched[-1], (feed, item, text)) for text in applies]
    left = [*(e.path for e in files.broken), *files.skipped]
    unread = sorted(path for path in left if not path.startswith(f"{TUNINGS}/"))
    if not total:
        those = "can be read" if unread else "a rule group asks for now"
        detail = f"It touches no rule that {those}"
    elif tried_by is not None:
        tuned = replace(files, tunings={**files.tunings, name: tuning})
        try:
            why = tried_by.tuning_refusals(tuned, name, [rule for _, rule in texts])
            for (row, _), refused in zip(texts, why, strict=True):
                row.left_out |= refused
        except PassStoppedError as exc:
            detail = f"Whether each rule can take it isn't known: {exc}"
    return RuleTuningResponse(
        name=name,
        tuning=tuning,
        touches=touched,
        touches_total=total,
        unreachable=unread,
        detail=detail,
        dry_run=dry_run,
    )


def _touches(feed_type: FeedType, held: Sequence[Tuning], item: CatalogueItem, text: str) -> bool:
    try:
        return bool(touching(feed_type, held, item, text))
    except Exception:  # an edit nothing can read makes no rule
        return False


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
    files, asked = _read_rules(request, deploy_repo(request))
    rows = [_answer(name, held, files, asked) for name, held in sorted(files.tunings.items())]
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
    response.headers["ETag"] = f'"{etag}"'
    return _answer(name, tuning, *_read_rules(request, gc))


@router.put(
    "/{name}",
    response_model=RuleTuningResponse,
    responses={
        200: {"headers": _ETAG},
        202: {**to_review(RuleTuningResponse)[202], "headers": _ETAG},
        409: {
            "description": (
                "A tuning of the name, in any case, is there or in review (code name_taken), "
                f"or {UNREADABLE}"
            )
        },
        422: {"description": "It isn't a Sigma Filter, tests what no hunt can or is too large"},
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
    rule_pass = getattr(request.app.state, "rule_pass", None)

    def attempt() -> tuple[RuleTuningResponse, str, WriteOutcome | None]:
        current, head = doc_at_head(gc, TUNINGS, name)
        preconditions.check(doc_etag(current))
        if current is None and name.casefold() in {held.casefold() for held in gc.list(TUNINGS)}:
            raise ProblemError(409, f"A tuning already has the name {name!r}", code="name_taken")
        if dry_run:
            gc.check(TUNINGS, name, doc)
        # Built first, so nothing that can fail comes after the commit.
        read_now = _read_rules(request, gc)
        result = _answer(name, body, *read_now, dry_run=dry_run, tried_by=rule_pass)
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
                summary="set the rule tuning" if current else "add the rule tuning",
                writes=[(TUNINGS, name, doc)],
                head=head,
                create_only=current is None,
            ),
        )

    result, change, outcome = gc.retry_on_conflict(attempt)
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

    def attempt() -> tuple[RuleTuningResponse, WriteOutcome | None]:
        with gc.reading():
            current, head = doc_at_head(gc, TUNINGS, name)
            tuning = _tuning(gc, name)
        preconditions.check(doc_etag(current))
        result = _answer(name, tuning, *_read_rules(request, gc), dry_run=dry_run)
        if dry_run:
            return result, None
        return result, commit(
            request,
            user,
            role=_WRITE,
            scope=name,
            summary="remove the rule tuning",
            deletions=[(TUNINGS, name)],
            head=head,
        )

    result, outcome = gc.retry_on_conflict(attempt)
    if outcome is None:
        return result
    audit_resource_change(
        user.user_id, "rule_tuning", name, "deleted", review_audit_detail(outcome)
    )
    mark_review(response, result, outcome)
    request_pass(request, outcome)
    return result
