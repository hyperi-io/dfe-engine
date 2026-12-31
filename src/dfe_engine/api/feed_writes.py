#  Project:      dfe-engine
#  File:         api/feed_writes.py
#  Purpose:      What the feed, rule group and tuning routes share: reads, ETags and governed writes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Reads of the feed files for a caller, and one conditional write to main or to review."""

import hashlib
from collections.abc import Sequence
from typing import Any

from fastapi import Request, Response
from pydantic import BaseModel, Field
from scalo.api import ListQuery, Page, ProblemError, paginate
from scalo.logger import logger

from dfe_engine.api.deps import held_orgs, reads_every_org
from dfe_engine.api.review import ReviewFields, name_taken, set_review_headers
from dfe_engine.auth.models import AuthContext
from dfe_engine.feeds.models import RuleGroup
from dfe_engine.feeds.rule_pass import PassStoppedError
from dfe_engine.feeds.store import BrokenFileError, FeedFiles
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import (
    GitCrud,
    ResourceExistsError,
    ResourceNotFoundError,
    load_fault,
)
from dfe_engine.gitcrud.routing import WriteOutcome, WritePosture
from dfe_engine.packs.record import canonical
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    503: {"description": "No deploy repo, where feeds and rule groups live"}
}

CONDITIONAL: dict[int | str, dict[str, Any]] = {
    412: {
        "description": (
            "Someone else changed it (code etag_mismatch) or created it (code resource_exists): "
            "read it again"
        )
    },
    428: {"description": "Send If-Match, or If-None-Match: * to create"},
    503: {
        "description": (
            "No deploy repo, where feeds and rule groups live (code not_configured), or other "
            "writes kept moving it, so send this one again (code deploy_repo_busy)"
        )
    },
}

UNREADABLE = "a stored file it needs can't be read (code file_unreadable)"


def to_review(model: type[BaseModel]) -> dict[int | str, dict[str, Any]]:
    """The 202 a write answers where it went to a review branch."""
    return {202: {"model": model, "description": "Sent to a review branch, named in the body"}}


class Listed[T](Page[T]):
    """One page of a list, and what it couldn't read."""

    unreachable: list[str] = Field(
        default_factory=list,
        description=(
            "Stored files that can't be read or whose name can't be used, and on the feed "
            "list each review branch whose name isn't UTF-8, so a list may be short. Empty "
            "for a caller bound to orgs"
        ),
    )


def listed_page[T](
    rows: Sequence[T],
    query: ListQuery,
    files: FeedFiles,
    *under: str,
    orgs: frozenset[str] | None = None,
) -> Listed[T]:
    """A page of *rows*, naming what of *files* was left out *under* these prefixes."""
    left = [*(e.path for e in files.broken), *files.skipped]
    named = [] if orgs is not None else [path for path in left if path.startswith(under)]
    return Listed[T](**dict(paginate(rows, query)), unreachable=sorted(named))


_KINDS = {
    "feeds": "Feed",
    "rule_groups": "Rule group",
    "rule_tunings": "Rule tuning",
    "rule_choices": "Rule choice",
}


def deploy_repo(request: Request) -> GitCrud:
    """Return the deploy repo.

    Raises:
        ProblemError: 503 where there is none.
    """
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        raise ProblemError(
            503, "feeds live in a deploy repo, and this one has none", code="not_configured"
        )
    return gc


def refuse_unknown_type(request: Request, feed_type: str) -> None:
    """Refuse a feed of a type this engine reads none of.

    Raises:
        ProblemError: 422 ``unknown_feed_type``.
    """
    types = getattr(request.app.state, "feed_types", {})
    if feed_type not in types:
        known = ", ".join(sorted(types)) or "none"
        raise ProblemError(
            422,
            f"This engine reads no feed type {feed_type!r}: it reads {known}",
            code="unknown_feed_type",
        )


def doc_etag(doc: dict[str, Any] | None) -> str | None:
    """The ETag of a stored document, None where there is none."""
    if doc is None:
        return None
    return hashlib.sha256(canonical(doc).encode()).hexdigest()[:32]


def doc_at_head(gc: GitCrud, cls_name: str, name: str) -> tuple[dict[str, Any] | None, str | None]:
    """A stored document, or None, with the head it was read at.

    Raises:
        ProblemError: 409 ``file_unreadable``.
    """
    with gc.reading():
        head = gc.head_revision()
        try:
            return gc.get(cls_name, name), head
        except ResourceNotFoundError:
            return None, head
        except STORED_YAML_ERRORS as exc:
            raise unreadable(BrokenFileError(cls_name, name, load_fault(exc)), None) from exc


def visible_orgs(request: Request, user: AuthContext, action: str) -> frozenset[str] | None:
    """The orgs a caller bound to orgs may see, or None for one who reads every org."""
    if not request.app.state.settings.auth.enabled or reads_every_org(request, user, action):
        return None
    return frozenset(org.name for org in held_orgs(request, user, action))


def visible_groups(
    groups: dict[str, RuleGroup], orgs: frozenset[str] | None
) -> dict[str, RuleGroup]:
    """The groups a caller sees: all of them, or those naming one of their orgs."""
    if orgs is None:
        return groups
    return {name: group for name, group in groups.items() if orgs & set(group.orgs)}


def unreadable(
    exc: BrokenFileError | PassStoppedError, orgs: frozenset[str] | None
) -> ProblemError:
    """The 409 a stored file that can't be read answers, unnamed to a caller bound to orgs."""
    if orgs is None:
        return ProblemError(409, str(exc), code="file_unreadable")
    logger.warning("A file rule feeds need can't be read", reason=str(exc))
    return ProblemError(
        409,
        "A file of the deploy repo can't be read, so an administrator has to fix it",
        code="file_unreadable",
    )


def mark_review(response: Response, result: ReviewFields, outcome: WriteOutcome) -> None:
    """Answer 202 and name the review branch on *result*, where the write went to one."""
    if not outcome.review_required:
        return
    set_review_headers(response, review_required=True, pr_url=outcome.pr_url)
    response.status_code = 202
    result.review_required = True
    result.pr_url, result.review_branch = outcome.pr_url, outcome.branch


def request_pass(request: Request, outcome: WriteOutcome) -> None:
    """Ask for the pass that works the rules out again, once main has moved."""
    trigger = getattr(request.app.state, "rule_feeds_pass", None)
    if trigger is not None and not outcome.review_required:
        trigger.request()


def commit(
    request: Request,
    user: AuthContext,
    *,
    role: str,
    scope: str,
    summary: str,
    writes: Sequence[tuple[str, str, dict[str, Any]]] = (),
    deletions: Sequence[tuple[str, str]] = (),
    head: str | None,
    create_only: bool = False,
) -> WriteOutcome:
    """Commit one change worked out at *head*, to main or to a review branch.

    Run it in ``GitCrud.retry_on_conflict`` with the reads and checks behind the change,
    so they are done again at each newer head.

    Raises:
        ConcurrencyConflictError: The deploy repo moved off *head*.
        ProblemError: 409 ``name_taken``, where a create finds the name taken.
    """
    gc = deploy_repo(request)
    state = request.app.state
    posture = WritePosture.from_settings(state.settings, forge=getattr(state, "forge", None))
    message = build_message(
        CommitContext(ctype="cfg", scope=scope, summary=summary, actor=user.user_id, role=role)
    )
    cls_name, name = writes[0][:2] if writes else deletions[0]

    try:
        return posture.route(
            gc=gc,
            cls_name=cls_name,
            name=name,
            actor=user.user_id,
            title=message.splitlines()[0],
            write=lambda branch: gc.put_many(
                writes,
                user.user_id,
                message,
                branch=branch,
                deletions=deletions,
                base_revision=head,
                create_only=create_only,
            ),
            create_only=create_only,
        )
    except ResourceExistsError as exc:
        raise name_taken(_KINDS[cls_name], name, exc.branch, code="name_taken") from exc
