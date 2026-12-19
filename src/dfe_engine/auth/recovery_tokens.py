#  Project:      dfe-engine
#  File:         auth/recovery_tokens.py
#  Purpose:      Single-use recovery tokens, hashed in the deploy repo beside the break-glass hash
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Recovery tokens: the alternative to handing an operator the break-glass password.

An admin issues a set, typically at the end of setup, and sees each token once.
Each opens one recovery session (:mod:`dfe_engine.api.recovery_session`), the same
narrow session break-glass opens, and is burnt by that sign-in. The hashes live in
the deploy repo beside the break-glass hash, so a set survives losing the engine,
the account store and the UI it exists to recover::

    # governance/settings/auth.yaml
    recovery_tokens:
      issued_at: "2026-12-19T02:00:00+00:00"
      issued_by: alice
      tokens:
        3f9a1c2e:                 # the token's id, its plaintext short token
          hash: sha384:...        # the only part of the secret kept
          used_at: ""             # when it was burnt
          session: ""             # the session it opened, cleared when that ends

A new set replaces the old one in one commit, so every old token and every session
one opened stops working at once. The admin who issues it is signed in and can
issue again if the printout is lost. The token format, hash and constant-time
compare are the API keys' (:func:`~dfe_engine.auth.api_keys.mint_token`).
"""

import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from dfe_engine.auth.api_keys import mint_token, parse_token, token_matches
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, GitCrud, ResourceNotFoundError

# The governed settings doc the break-glass hash is committed to.
CLASS = "gov_settings"
NAME = "auth"
KEY = "recovery_tokens"

KIND = "rt"
SUBJECT_PREFIX = "recovery-token:"
MAX_SET = 20

# A burn that loses the race to another write reads the doc again, this many times in all.
_BURN_ATTEMPTS = 3


class RecoveryTokensBusyError(Exception):
    """The deploy repo kept moving under a burn, so the token was left unburnt."""


@dataclass(frozen=True, slots=True)
class IssuedSet:
    """A new set: the tokens, shown once, and when it was issued."""

    tokens: list[str]
    issued_at: str


@dataclass(frozen=True, slots=True)
class SetStatus:
    """The current set, without its hashes."""

    issued_at: str
    issued_by: str
    issued: int
    remaining: int


@dataclass(frozen=True, slots=True)
class Redeemed:
    """A burnt token: its id, the session marker it opened, and how many are left."""

    token_id: str
    marker: str
    remaining: int


def subject(token_id: str) -> str:
    """The ``sub`` a session opened by *token_id* carries."""
    return f"{SUBJECT_PREFIX}{token_id}"


def _entries(doc: dict) -> dict[str, dict]:
    """The token entries of an auth settings doc, by id. Anything malformed reads as none."""
    section = doc.get(KEY)
    tokens = section.get("tokens") if isinstance(section, dict) else None
    if not isinstance(tokens, dict):
        return {}
    return {str(key): entry for key, entry in tokens.items() if isinstance(entry, dict)}


def _remaining(entries: dict[str, dict]) -> int:
    return sum(1 for entry in entries.values() if not entry.get("used_at"))


def _read(crud: GitCrud) -> dict:
    """The auth settings doc. Absent reads as empty."""
    try:
        return crud.get(CLASS, NAME)
    except ResourceNotFoundError:
        return {}


def issue(crud: GitCrud, count: int, actor: str) -> IssuedSet:
    """Commit a new set of *count* tokens, replacing and so revoking the old one.

    Args:
        crud: The deploy repo.
        count: How many tokens, 1 to :data:`MAX_SET`.
        actor: Who issued them, recorded with the set and on the commit.

    Returns:
        The tokens, which exist nowhere else once this returns.

    Raises:
        ValueError: *count* is out of range.
    """
    if not 1 <= count <= MAX_SET:
        raise ValueError(f"A recovery token set holds 1 to {MAX_SET} tokens, not {count}")
    entries: dict[str, dict] = {}
    tokens: list[str] = []
    while len(tokens) < count:
        token_id, token, token_hash = mint_token(KIND)
        if token_id in entries:
            continue
        entries[token_id] = {"hash": token_hash, "used_at": "", "session": ""}
        tokens.append(token)
    issued_at = datetime.now(UTC).isoformat()
    section = {"issued_at": issued_at, "issued_by": actor, "tokens": entries}
    message = build_message(
        CommitContext(
            ctype="rbac", scope=NAME, summary=f"issue {count} recovery tokens", actor=actor
        )
    )
    crud.set_key(CLASS, NAME, KEY, section, actor, message=message)
    return IssuedSet(tokens=tokens, issued_at=issued_at)


def status(crud: GitCrud) -> SetStatus:
    """The current set's issue record and how many of its tokens are unused."""
    doc = _read(crud)
    section = doc.get(KEY)
    if not isinstance(section, dict):
        section = {}
    entries = _entries(doc)
    return SetStatus(
        issued_at=str(section.get("issued_at", "")),
        issued_by=str(section.get("issued_by", "")),
        issued=len(entries),
        remaining=_remaining(entries),
    )


def token_id_of(token: str) -> str:
    """The id a submitted token names, for the audit trail, or empty when it is not a token."""
    parsed = parse_token(token, KIND)
    return parsed[0] if parsed is not None else ""


def redeem(crud: GitCrud, token: str) -> Redeemed | None:
    """Burn *token* and open its session, or None when it is not an unused token of the set.

    The burn is a commit conditional on the revision the token was read at, so two
    replicas redeeming one token at once cannot both win: the loser reads the doc
    again and finds it used.

    Raises:
        RecoveryTokensBusyError: Other writes moved the deploy repo on every attempt.
    """
    parsed = parse_token(token, KIND)
    if parsed is None:
        return None
    token_id, secret = parsed
    for _attempt in range(_BURN_ATTEMPTS):
        try:
            doc, revision = crud.get_with_revision(CLASS, NAME)
        except ResourceNotFoundError:
            return None
        entries = _entries(doc)
        entry = entries.get(token_id)
        if entry is None or not token_matches(str(entry.get("hash", "")), secret):
            return None
        if entry.get("used_at"):
            return None
        marker = secrets.token_hex(16)
        entry.update({"used_at": datetime.now(UTC).isoformat(), "session": marker})
        message = build_message(
            CommitContext(
                ctype="rbac",
                scope=NAME,
                summary=f"burn recovery token {token_id}",
                actor=subject(token_id),
            )
        )
        try:
            crud.put(CLASS, NAME, doc, subject(token_id), message, base_revision=revision)
        except ConcurrencyConflictError:
            continue
        return Redeemed(token_id=token_id, marker=marker, remaining=_remaining(entries))
    raise RecoveryTokensBusyError("The deploy repo kept changing; try the token again")


def session_live(crud: GitCrud, token_id: str, marker: str) -> bool:
    """Whether the session *token_id* opened under *marker* is still the token's session."""
    entry = _entries(_read(crud)).get(token_id)
    if not marker or entry is None:
        return False
    return hmac.compare_digest(str(entry.get("session", "")), marker)


def end_session(crud: GitCrud, token_id: str, actor: str) -> None:
    """End the session *token_id* opened. A token with none open, or no longer in the set, is left alone."""
    entry = _entries(_read(crud)).get(token_id)
    if entry is None or not entry.get("session"):
        return
    message = build_message(
        CommitContext(
            ctype="rbac",
            scope=NAME,
            summary=f"end recovery token {token_id}'s session",
            actor=actor,
        )
    )
    crud.set_key(CLASS, NAME, f"{KEY}.tokens.{token_id}.session", "", actor, message=message)
