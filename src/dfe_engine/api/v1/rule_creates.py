#  Project:      dfe-engine
#  File:         api/v1/rule_creates.py
#  Purpose:      Check, save, edit and delete a rule, and find the one a repeated create made
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What both versions of the rules API do to check, create, edit or delete a rule.

The write is create-only, so two engine replicas that create one name keep both rules.
A create sent again answers with the rule or the review the first one made.
"""

import contextlib
import itertools
import math
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import Request, Response
from pydantic import BaseModel, Field
from scalo.api import ProblemError
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    HuntConfigReg,
    RuleReg,
    bound_account,
    held_tenant_ids,
    is_action_allowed,
)
from dfe_engine.api.errors import ErrorCode, empty_filter_refusal
from dfe_engine.api.review import apply_review_headers, name_taken, review_audit_detail
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.jit import API_KEY_SUBJECT_PREFIX
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud.routing import WriteOutcome
from dfe_engine.hunts.customers import hunt_tenant_ids, orgs_of
from dfe_engine.hunts.deploy_repo import EditedMeanwhileError
from dfe_engine.hunts.hunt_config_registry import HuntConfigNotFoundError, default_display_name
from dfe_engine.hunts.rule_condition import RuleCondition
from dfe_engine.hunts.rule_creation_service import CostEstimate, RuleCreateResult
from dfe_engine.hunts.rule_guard import source_label
from dfe_engine.hunts.rule_model import Rule, RuleText
from dfe_engine.hunts.rule_names import RuleNameError, feed_origin, rule_entries
from dfe_engine.hunts.rule_registry import PendingRule, RuleExistsError, RuleNotFoundError
from dfe_engine.names import MAX_NAME_LENGTH
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

# The number that ends a rule id, as in ``slow-search-2``.
_ID_NUMBER = re.compile(r"-([0-9]+)$")

# What every id of one saved search starts with, however long its number.
_STEM_LENGTH = MAX_NAME_LENGTH - 8

# Each lost race means another create landed, so this many in a row is not a race.
_CREATE_ATTEMPTS = 5

EDIT_REFUSED: dict[int | str, dict[str, Any]] = {
    409: {
        "description": (
            "A rule feed writes it (code generated_rule), it changed while this request was "
            "writing it (code conflict), or its file can't be read (code file_unreadable)"
        )
    }
}

DELETE_REFUSED: dict[int | str, dict[str, Any]] = {
    409: {
        "description": (
            "A rule feed writes it (code generated_rule), a hunt names it (code conflict), or "
            "its file can't be read (code file_unreadable)"
        )
    }
}


class SqlValidationRequest(BaseModel):
    """Body for validating a rule's SQL."""

    sql: str = Field(description="Full SELECT ... FROM ... query to validate")


class SqlValidationError(BaseModel):
    """One error in rule SQL, with where it is and a suggested fix."""

    message: str
    position: int | None = None
    suggestion: str | None = None
    clickhouse_code: int | None = Field(
        default=None, description="ClickHouse's error code, when the message restates its error"
    )
    clickhouse_error: str | None = Field(
        default=None, description="ClickHouse's error name, when the message restates its error"
    )


class SqlValidationResponse(BaseModel):
    """Whether rule SQL is valid, and its errors."""

    valid: bool
    errors: list[SqlValidationError] = Field(default_factory=list)


class RulePreviewRequest(RuleText):
    """A condition to compile and check as a save would, without saving it."""

    source: str = Field(description="Source label whose table the condition reads")
    condition: RuleCondition
    cel_filter: str | None = Field(default=None, description="CEL expression ANDed in, as on save")
    cost_window_minutes: int | None = Field(
        default=None,
        description=(
            "Lookback window in minutes the volume preview counts over. Absent or 0 uses the "
            "deployment's preview window."
        ),
    )
    name: str | None = Field(
        default=None,
        description=(
            "The rule being edited. The volume preview then counts the orgs the hunts that "
            "run it, and the hunt it names, run it for"
        ),
    )
    hunt_name: str | None = Field(
        default=None,
        description="The hunt the rule names as its own, which the count follows. Defaults to the stored rule's",
    )


class RulePreviewResponse(BaseModel):
    """What a save of the condition would compile to and find, and nothing written."""

    user_sql: str = Field(
        description="The rule SQL the condition compiles to, empty when it does not"
    )
    source_db: str | None = None
    source_table: str | None = None
    where_clause: str = Field(description="The detection WHERE the rule would store")
    sql_errors: list[SqlValidationError] = Field(
        default_factory=list, description="Why a save would be refused as invalid"
    )
    matches_everything: str | None = Field(
        default=None,
        description="Why a save would be refused for matching every event, when it would",
    )
    cost_estimate: CostEstimate | None = None


@dataclass(frozen=True, slots=True)
class SavedRule:
    """What a create from a search came to.

    Attributes:
        rule: The rule it made, or the one an earlier create of the same search made.
        repeated: Whether an earlier create made it.
        branch: The review branch a repeated rule waits on, None when it is on main.
        outcome: Where a new rule was written, or the review of the caller's repeated one.
            None off gitops, and for any other repeated rule.
    """

    rule: Rule
    repeated: bool = False
    branch: str | None = None
    outcome: WriteOutcome | None = None

    @property
    def pr_url(self) -> str | None:
        """The PR this create opened, None when it opened none."""
        return self.outcome.pr_url if self.outcome else None


def save_new_rule(
    registry: RuleReg, rule: Rule, *, request: Request, user: CurrentUser
) -> WriteOutcome | None:
    """Save a rule under the name its author gave it, which no other rule may have.

    The author's own create sent again answers with the review the first one opened.

    Raises:
        ProblemError: 409 ``conflict``, when the name is taken.
    """
    try:
        return registry.save(rule, created_by=user.user_id, create_only=True)
    except RuleExistsError as exc:
        taken = exc
    key = rule.rule_id.casefold()
    made = _caller_made_at(request, user.user_id)
    waiting = registry.pending_creates(
        lambda name: name.casefold() in (key, key.rstrip("-")),
        rule.where_clause,
        lambda held: held.model_copy(update={"created_at": rule.created_at}) == rule,
    )
    for pending in waiting:
        outcome = _review_again(registry, pending, user, made)
        if outcome is not None:
            return outcome
    raise name_taken("Rule", rule.rule_id, taken.branch)


def map_sql_errors(errors: Iterable[Any]) -> list[SqlValidationError]:
    """The errors of a rule check as the API answers them."""
    return [
        SqlValidationError(
            message=e.message,
            position=getattr(e, "position", None),
            suggestion=getattr(e, "suggestion", None),
            clickhouse_code=getattr(e, "clickhouse_code", None),
            clickhouse_error=getattr(e, "clickhouse_error", None),
        )
        for e in errors
    ]


def save_blockers(result: RuleCreateResult) -> list[SqlValidationError]:
    """Why a save of the checked rule is refused as invalid, empty when it is not.

    SQL that does not validate is refused on its SQL errors. SQL that validates
    can still leave nothing to run, such as a search with no filter, which the
    rule's own execution check reports.
    """
    sql_errors = map_sql_errors(result.sql_errors or [])
    if not sql_errors:
        sql_errors = [SqlValidationError(message=m) for m in result.rule.validate_rule()]
    return sql_errors


def refuse_uncompilable(result: RuleCreateResult) -> None:
    """Refuse, before anything is written, a rule the hunt runner cannot compile.

    Raises:
        ProblemError: 422 ``rule_empty_filter`` when the SQL left no filter, with the time
            bounds taken out in ``dropped_bounds``. Else 422 ``invalid_sql``, every error in
            ``sql_errors``.
    """
    empty = empty_filter_refusal(result)
    if empty is not None:
        raise empty
    sql_errors = save_blockers(result)
    if not sql_errors:
        return
    raise ProblemError(
        422,
        "Rule not saved: " + "; ".join(e.message for e in sql_errors),
        code=ErrorCode.INVALID_SQL,
        sql_errors=[e.model_dump(exclude_none=True) for e in sql_errors],
    )


def refuse_matches_everything(result: RuleCreateResult) -> None:
    """Refuse, before anything is written, a rule whose condition matches every event.

    Raises:
        ProblemError: 422 ``rule_matches_everything``, with the source and the
            detection WHERE in context.
    """
    if not result.matches_everything:
        return
    raise ProblemError(
        422,
        result.matches_everything,
        code=ErrorCode.RULE_MATCHES_EVERYTHING,
        source=source_label(result.rule),
        where_clause=result.rule.where_clause,
    )


def _generated(name: str) -> ProblemError:
    return ProblemError(
        409,
        f"Rule '{name}' is written from a rule feed, which would write it again: "
        "copy it to a rule of your own, or turn its item off in the feed",
        code="generated_rule",
    )


def _file_unreadable(name: str, exc: Exception) -> ProblemError:
    logger.warning("stored rule unreadable", rule=name, error=str(exc))
    return ProblemError(
        409, f"The file of rule '{name}' can't be read, so fix it there", code="file_unreadable"
    )


def _changed_meanwhile(name: str) -> ProblemError:
    return ProblemError(
        409,
        f"Rule '{name}' changed while this request was writing it: read it again",
        code="conflict",
    )


def hunts_naming(hunts: Any, rule: str) -> tuple[set[str], list[str]]:
    """The hunts whose file names *rule*, and the hunts whose file can't be read."""
    named: set[str] = set()
    unread: list[str] = []
    for row in hunts.list_hunts():
        if row.get("error"):
            unread.append(row["name"])
        elif rule in row["rules"]:
            named.add(row["name"])
    if unread:
        logger.warning("stored hunts unreadable", hunts=unread)
    return named, unread


def rule_to_edit(registry: RuleReg, name: str) -> tuple[str, Rule]:
    """The stored rule a person may edit, and the text of its file.

    Raises:
        ProblemError: 404 where there is none, 409 where the engine writes it from a feed
            or its file can't be read.
    """
    try:
        text, rule = registry.read(name)
    except RuleNameError:
        text, rule = "", None
    except STORED_YAML_ERRORS as exc:
        raise _file_unreadable(name, exc) from exc
    if rule is None:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found")
    if feed_origin({"origin": rule.origin}) is not None:
        raise _generated(name)
    return text, rule


def save_edited_rule(
    registry: RuleReg, rule: Rule, stored: str, *, user: CurrentUser, response: Response
) -> None:
    """Save an edit of a rule while its file still holds *stored*.

    Raises:
        ProblemError: 409 ``conflict``, when another write changed it.
    """
    name = rule.rule_id
    try:
        outcome = registry.save(rule, created_by=user.user_id, expected=stored)
    except EditedMeanwhileError as exc:
        raise _changed_meanwhile(name) from exc
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", name, "updated", review_audit_detail(outcome))


def remove_rule(
    registry: RuleReg, hunts: HuntConfigReg, name: str, *, user: CurrentUser, response: Response
) -> None:
    """Delete a rule no hunt names, while its file holds what was checked.

    Raises:
        ProblemError: 404 where there is none, 409 where the engine writes it from a feed,
            a hunt names it, a hunt can't be read or another write changed it.
    """
    try:
        text, rule = registry.read(name)
    except STORED_YAML_ERRORS:
        # A file that holds no rule is deleted as it is.
        text, rule = None, None
    if rule is not None and feed_origin({"origin": rule.origin}) is not None:
        raise _generated(name)
    used_by, unread = hunts_naming(hunts, name)
    if used_by:
        named = ", ".join(sorted(used_by))
        raise ProblemError(409, f"Rule '{name}' is referenced by hunt(s): {named}", code="conflict")
    if unread:
        raise ProblemError(
            409,
            "A hunt's file can't be read, so whether it runs this rule isn't known: "
            "fix or delete the hunt the hunt list marks with an error",
            code="file_unreadable",
        )
    try:
        outcome = registry.delete(name, created_by=user.user_id, expected=text)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None
    except EditedMeanwhileError as exc:
        raise _changed_meanwhile(name) from exc
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", name, "deleted", review_audit_detail(outcome))


def _review_again(
    registry: RuleReg, pending: PendingRule, user: CurrentUser, made: float
) -> WriteOutcome | None:
    """The review the caller's waiting rule is in, its PR opened again where it has none.

    None for another author's rule, and for one that no longer waits.
    """
    if pending.rule is None or not _is_author(pending, user, made):
        return None
    try:
        return registry.save(pending.rule, created_by=user.user_id, create_only=True)
    except RuleExistsError:
        return None


def save_search_rule(
    label: str | None,
    repeats: Callable[[Rule], bool],
    where: str,
    check: Callable[[str], Rule],
    *,
    registry: RuleReg,
    hunts: Any,
    request: Request,
    user: CurrentUser,
) -> SavedRule:
    """Save the rule a search makes under the next free id, or find the one it already made.

    Args:
        label: The saved search's name, which the id is made from.
        repeats: Whether a rule is what this search makes, its id and label aside.
        where: The condition the search makes.
        check: Checks the rule under an id and returns it as it is stored. It refuses with
            a ProblemError.
        registry: The rule registry.
        hunts: The hunt registry, None where the deployment has none.
        request: The request.
        user: The caller.

    Raises:
        ProblemError: 409 ``conflict``, when another create took each id first.
    """
    bases = _rule_id_bases(label)
    name = (label or "").strip()
    readable = is_action_allowed(request, user, scopes_dict["rule_read"])
    made = _caller_made_at(request, user.user_id)
    may_tell = _telling_test(hunts, request, user, made) if readable else None

    def is_repeat(rule: Rule) -> bool:
        # A stored label is read back without its outer spaces.
        named = rule.name == (name or default_display_name(rule.rule_id))
        return bool(may_tell is not None and where) and named and repeats(rule)

    for _ in range(_CREATE_ATTEMPTS):
        pending = registry.pending_creates(
            lambda held: _id_number(held, bases) is not None, where, is_repeat
        )
        # Looked for before ClickHouse is asked, since a retry follows a create too slow for its caller.
        stored = _rules_named(registry, bases, where)
        repeat = _repeated_rule(stored, pending, bases, is_repeat, may_tell) if may_tell else None
        if repeat is not None:
            rule, held = repeat
            logger.info("Create from a search repeated a rule", rule_id=rule.rule_id)
            if held is None:
                return SavedRule(rule, repeated=True)
            outcome = _review_again(registry, held, user, made)
            return SavedRule(rule, repeated=True, branch=held.branch, outcome=outcome)
        waiting = {held.name for held in pending}
        if hunts is not None:
            # A hunt in review would run whichever rule holds the name once it merged.
            waiting |= hunts.rule_names_in_review([base[:_STEM_LENGTH] for base in bases])
        rule = check(unique_rule_id(registry, label, waiting))
        try:
            outcome = registry.save(rule, created_by=user.user_id, create_only=True)
        except RuleExistsError:
            logger.info("Another create took the rule id first", rule_id=rule.rule_id)
            continue
        audit_resource_change(
            user.user_id, "rule", rule.rule_id, "created", review_audit_detail(outcome)
        )
        return SavedRule(rule, outcome=outcome)
    raise ProblemError(409, f"Every id made from '{bases[0]}' was taken first", code="conflict")


def _telling_test(
    hunts: Any, request: Request, user: CurrentUser, made: float
) -> Callable[[Rule, PendingRule | None], bool]:
    """Whether a caller may be told of a rule, and of what it waits on, None when it is on main.

    A caller held to some orgs is not told of a rule a hunt runs over any other org. Whose
    orgs a waiting rule's own hunt reads is unknown until main holds the hunt, so only the
    rule's author is told of it.
    """
    held = held_tenant_ids(request, user, scopes_dict["rule_read"])

    def may_tell(rule: Rule, pending: PendingRule | None) -> bool:
        own = rule.hunt_name
        if held is None:
            return True
        # A hunt nobody can read may run the rule over another org.
        if hunts is not None and hunts_naming(hunts, rule.rule_id)[1]:
            return False
        unseen = pending is not None and own and (hunts is None or not hunts.exists(own))
        if unseen and not _is_author(pending, user, made):
            return False
        return _runs_within(hunts_of_rule(hunts, rule.rule_id, own), held)

    return may_tell


def _is_author(pending: PendingRule, user: CurrentUser, made: float) -> bool:
    """Whether the caller, whose account was *made* then, committed the waiting rule.

    An account made after the rule is not its author, whatever its name.
    """
    # A commit's time is its second with the fraction cut off.
    return pending.actor == user.user_id and pending.committed_at + 1 > made


def hunts_of_rule(hunts: Any, rule: str, hunt_name: str | None) -> list[dict[str, Any]]:
    """The stored hunts that run a rule, and the one it names as its own, where they read."""
    if hunts is None:
        return []
    named, unread = hunts_naming(hunts, rule)
    if hunt_name and hunt_name not in unread:
        named.add(hunt_name)
    definitions = []
    for name in sorted(named):
        try:
            definitions.append(hunts.get(name))
        except HuntConfigNotFoundError:
            continue
    return definitions


def preview_tenant_ids(
    request: Request,
    user: CurrentUser,
    hunts: Any,
    rule: str,
    hunt_name: str | None,
    *,
    action: str = scopes_dict["rule_write"],
) -> list[str] | None:
    """The orgs a rule write's volume preview counts, or None for every org.

    A rule a hunt runs, or names as its hunt, is counted over the orgs those hunts run it
    for. Every rule is held to the orgs its author may read as well, so a count never
    reports another org's rows.

    Args:
        request: The request, for the role definitions and the org registry.
        user: The rule's author.
        hunts: The hunt registry, or None where the deployment carries none.
        rule: The rule's name.
        hunt_name: The hunt the rule names as its own, if any.
        action: What the caller holds the orgs for, ``rule:validate`` where nothing is saved.

    Returns:
        The tenant ids, sorted, or None when the author reads every org and no hunt
        runs the rule.
    """
    readable = held_tenant_ids(request, user, action)
    running = hunts_of_rule(hunts, rule, hunt_name)
    if not running:
        return readable
    hunt_ids: set[str] = set()
    for hunt in running:
        entries = [e for e in rule_entries(hunt.get("rules")) if e["rule_name"] == rule]
        for entry in entries or [{}]:
            with contextlib.suppress(ValueError):  # the runner reads no org for it
                orgs = orgs_of(hunt, entry)
                hunt_ids |= set(orgs.listed) - orgs.held
    return sorted(hunt_ids if readable is None else hunt_ids & set(readable))


def repeat_warning(branch: str | None) -> str:
    """What a repeated create tells the author it left undone."""
    if branch is None:
        return (
            "This rule was already saved, so no new one was made. Its alert volume was not "
            "measured again."
        )
    return (
        f"A rule for this search is already waiting for review (branch {branch}), so no new one "
        "was made. Its alert volume was not measured again."
    )


def _caller_made_at(request: Request, user_id: str) -> float:
    """When the account or API key *user_id* names was made, infinity when that is unknown."""
    if user_id.startswith(API_KEY_SUBJECT_PREFIX):
        holder = request.app.state.api_key_store.get(user_id.removeprefix(API_KEY_SUBJECT_PREFIX))
    else:
        holder = bound_account(request, user_id)
    if holder is None or not holder.created_at:
        return math.inf
    return datetime.fromisoformat(holder.created_at).timestamp()


def _repeated_rule(
    stored: Iterable[Rule],
    pending: Sequence[PendingRule],
    bases: Sequence[str],
    repeats: Callable[[Rule], bool],
    may_tell: Callable[[Rule, PendingRule | None], bool],
) -> tuple[Rule, PendingRule | None] | None:
    """The rule *repeats* and *may_tell* accept, and what it waits on, or None.

    The *stored* rules on main come before *pending*, which hold only those *repeats*
    accepted, and a lower number comes first.
    """
    for rule in stored:
        if repeats(rule) and may_tell(rule, None):
            return rule, None
    for held in sorted(pending, key=lambda rule: _id_number(rule.name, bases) or 0):
        if held.rule is not None and may_tell(held.rule, held):
            return held.rule, held
    return None


def _rules_named(registry: RuleReg, bases: Sequence[str], where: str) -> Iterator[Rule]:
    """The rules on main with the condition *where* and an id made from *bases*, lowest number first.

    Every stored name is looked at, since a deleted rule leaves a gap in the numbering.
    """
    numbered = [(_id_number(name, bases), name) for name in registry.names()]
    for _, name in sorted((number, name) for number, name in numbered if number is not None):
        rule = registry.get_storing(name, where)
        if rule is not None:
            yield rule


def _runs_within(hunts: list[dict[str, Any]], tenant_ids: list[str]) -> bool:
    """Whether every hunt reads only these orgs. One whose orgs can't be told does not."""
    for hunt in hunts:
        reads, unresolved = hunt_tenant_ids(hunt)
        if unresolved or not reads or not set(reads) <= set(tenant_ids):
            return False
    return True


def _rule_id_bases(text: str | None) -> tuple[str, ...]:
    """The slugs a rule name is made from for free text, the one a new rule takes first.

    A review branch's name drops a trailing dash, so no new id ends in one. Older engines
    kept the dash a long name was cut at, and their rules are still found under the second.
    """
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (text or "").strip()).strip("-").lower()
    cut = slug[:MAX_NAME_LENGTH]
    base = cut.rstrip("-") or "hyperdx-rule"
    return (base, cut) if cut and cut != base else (base,)


def unique_rule_id(registry, saved_search_name: str | None, waiting: Iterable[str] = ()) -> str:
    """Derive a rule id from the saved-search name that is not stored and not in *waiting*.

    The base is cut short to fit each ``-N`` suffix, so every candidate is a name a
    hunt can reference.
    """
    base = _rule_id_bases(saved_search_name)[0]
    candidates = (_numbered_rule_id(base, n) for n in itertools.count(1))
    taken = {name.casefold() for name in (*registry.names(), *waiting)}
    return next(name for name in candidates if name.casefold() not in taken)


def _numbered_rule_id(base: str, number: int) -> str:
    """The id the ``number``-th rule of one saved-search slug takes. The first is the slug."""
    suffix = f"-{number}" if number > 1 else ""
    return f"{base[: MAX_NAME_LENGTH - len(suffix)]}{suffix}"


def _id_number(name: str, bases: Sequence[str]) -> int | None:
    """Which rule of a saved search's *bases* an id names, or None when it names none."""
    key = name.casefold()
    suffix = _ID_NUMBER.search(key)
    number = int(suffix[1]) if suffix and key not in bases else 1
    return number if any(key == _numbered_rule_id(base, number) for base in bases) else None
