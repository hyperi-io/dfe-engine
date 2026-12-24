#  Project:      dfe-engine
#  File:         api/v1/rule_creates.py
#  Purpose:      Save a new rule under a name no other rule has, and find the one a repeat made
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What both versions of the rules API do to create a rule.

The write is create-only, so two engine replicas that create one name keep both rules.
A create sent again answers with the rule or the review the first one made.
"""

import itertools
import math
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import Request
from scalo.api import ProblemError
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    RuleReg,
    bound_account,
    held_tenant_ids,
    is_action_allowed,
)
from dfe_engine.api.review import review_audit_detail
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.jit import API_KEY_SUBJECT_PREFIX
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud.routing import WriteOutcome
from dfe_engine.hunts.customers import hunt_tenant_ids
from dfe_engine.hunts.hunt_config_registry import HuntConfigNotFoundError, default_display_name
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import PendingRule, RuleExistsError
from dfe_engine.names import MAX_NAME_LENGTH

# The number that ends a rule id, as in ``slow-search-2``.
_ID_NUMBER = re.compile(r"-([0-9]+)$")

# What every id of one saved search starts with, however long its number.
_STEM_LENGTH = MAX_NAME_LENGTH - 8

# Each lost race means another create landed, so this many in a row is not a race.
_CREATE_ATTEMPTS = 5


@dataclass(frozen=True, slots=True)
class SavedRule:
    """What a create from a search came to.

    Attributes:
        rule: The rule it made, or the one an earlier create of the same search made.
        repeated: Whether an earlier create made it.
        branch: The review branch a repeated rule waits on, None when it is on main.
        outcome: Where a new rule was written, None off gitops and for a repeated one.
    """

    rule: Rule
    repeated: bool = False
    branch: str | None = None
    outcome: WriteOutcome | None = None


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
    except RuleExistsError:
        pass
    key = rule.rule_id.casefold()
    made = _caller_made_at(request, user.user_id)
    waiting = registry.pending_creates(
        lambda name: name.casefold() == key,
        rule.where_clause,
        lambda held: held.model_copy(update={"created_at": rule.created_at}) == rule,
    )
    for pending in waiting:
        if pending.rule is not None and _is_author(pending, user, made):
            try:
                return registry.save(pending.rule, created_by=user.user_id, create_only=True)
            except RuleExistsError:
                break
    if waiting and not registry.name_exists(rule.rule_id):
        raise ProblemError(
            409,
            f"Rule '{rule.rule_id}' already exists on a review branch. Merge that review, or "
            "delete its branch to free the name",
            code="conflict",
        )
    raise ProblemError(409, f"Rule '{rule.rule_id}' already exists", code="conflict")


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
    may_tell = _telling_test(hunts, request, user) if readable else None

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
            logger.info("Create from a search repeated a rule", rule_id=repeat.rule.rule_id)
            return repeat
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
    hunts: Any, request: Request, user: CurrentUser
) -> Callable[[Rule, PendingRule | None], bool]:
    """Whether a caller may be told of a rule, and of what it waits on, None when it is on main.

    A caller held to some orgs is not told of a rule a hunt runs over any other org. Whose
    orgs a waiting rule's own hunt reads is unknown until main holds the hunt, so only the
    rule's author is told of it.
    """
    held = held_tenant_ids(request, user, scopes_dict["rule_read"])
    made = _caller_made_at(request, user.user_id)

    def may_tell(rule: Rule, pending: PendingRule | None) -> bool:
        own = rule.hunt_name
        if held is None:
            return True
        unseen = pending is not None and own and (hunts is None or not hunts.exists(own))
        if unseen and not _is_author(pending, user, made):
            return False
        return _runs_within(hunts_of_rule(hunts, rule.rule_id, own), held)

    return may_tell


def _is_author(pending: PendingRule, user: CurrentUser, made: float) -> bool:
    """Whether the caller, whose account was *made* then, committed the waiting rule.

    An account made after the rule is not its author, whatever its name.
    """
    return pending.actor == user.user_id and pending.committed_at >= made


def hunts_of_rule(hunts: Any, rule: str, hunt_name: str | None) -> list[dict[str, Any]]:
    """The stored hunts that run a rule, and the one it names as its own."""
    if hunts is None:
        return []
    named = set(hunts.hunt_names_referencing_rule(rule))
    if hunt_name:
        named.add(hunt_name)
    definitions = []
    for name in sorted(named):
        try:
            definitions.append(hunts.get(name))
        except HuntConfigNotFoundError:
            continue
    return definitions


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
) -> SavedRule | None:
    """The rule *repeats* and *may_tell* accept, or None.

    The *stored* rules on main come before *pending*, which hold only those *repeats*
    accepted, and a lower number comes first.
    """
    for rule in stored:
        if repeats(rule) and may_tell(rule, None):
            return SavedRule(rule, repeated=True)
    for held in sorted(pending, key=lambda rule: _id_number(rule.name, bases) or 0):
        if held.rule is not None and may_tell(held.rule, held):
            return SavedRule(held.rule, repeated=True, branch=held.branch)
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
