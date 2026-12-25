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

While ``auth.yaml`` doesn't load, no token or token session works. An earlier version
of the file could bring a burnt token back, so none is read.
"""

import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from dfe_engine.auth import auth_settings
from dfe_engine.auth.api_keys import mint_token, parse_token, token_matches
from dfe_engine.auth.auth_settings import CLASS, NAME, AuthSettingsError
from dfe_engine.auth.password_reviews import PasswordFile
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitops.repo import GitopsUnavailableError, PublishResult
from dfe_engine.yaml_utils import yaml_load_string

KEY = "recovery_tokens"

KIND = "rt"
SUBJECT_PREFIX = "recovery-token:"
MAX_SET = 20

# What this engine mints: an 8-hex-digit id and a 64-hex-digit secret.
_TOKEN_SHAPE = re.compile(r"[0-9a-f]{8}")
_SECRET_SHAPE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class IssuedSet:
    """A new set: the tokens, shown once, when it was issued, and the section that holds it."""

    tokens: list[str]
    issued_at: str
    section: dict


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


class _SetFile(PasswordFile):
    """The settings file, its reviews told apart by when their token set was issued."""

    __slots__ = ()

    def value(self, content: str) -> str:
        doc = yaml_load_string(content) or {}
        section = doc.get(KEY) if isinstance(doc, dict) else None
        return str(section.get("issued_at", "")) if isinstance(section, dict) else ""


SET_FILE = _SetFile(CLASS, NAME)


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
    """The auth settings doc. Absent reads as empty.

    Raises:
        AuthSettingsError: The file doesn't load.
        GitopsUnavailableError: The deploy repo isn't cloned.
    """
    try:
        doc = crud.get(CLASS, NAME)
    except ResourceNotFoundError:
        return {}
    except GitopsUnavailableError:
        raise
    except Exception:
        doc = None
    if not isinstance(doc, dict):
        # The parser's own error can quote the file, hashes included, so it isn't chained.
        raise AuthSettingsError(f"{auth_settings.path(crud)} in the deploy repo does not load")
    return doc


def _message(summary: str, actor: str) -> str:
    return build_message(CommitContext(ctype="rbac", scope=NAME, summary=summary, actor=actor))


def _update(
    crud: GitCrud, change: Callable[[dict], bool], actor: str, message: str
) -> PublishResult | None:
    """Apply *change* to auth.yaml and commit it onto the revision it was read at.

    A commit another writer lands between the read and the push is never written
    over: the write is retried on the new head instead. *change* edits the doc in
    place and returns False to leave the file as it is.

    Returns:
        The commit, or None when *change* left the file alone.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """

    def _attempt() -> PublishResult | None:
        auth_settings.check_writable(crud)
        try:
            doc, revision = crud.get_with_revision(CLASS, NAME)
        except ResourceNotFoundError:
            doc, revision = {}, crud.head_revision()
        if not change(doc):
            return None
        return crud.put(CLASS, NAME, doc, actor, message, base_revision=revision)

    return crud.retry_on_conflict(_attempt)


def new_set(count: int, actor: str) -> IssuedSet:
    """Mint *count* tokens and the section that holds their hashes, committing nothing.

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
    return IssuedSet(tokens=tokens, issued_at=issued_at, section=section)


def write_set(crud: GitCrud, issued: IssuedSet, actor: str, *, branch: str = "") -> PublishResult:
    """Commit *issued* in place of the current set, revoking it, to main or to a review *branch*.

    On main the commit is conditional, so a peer's change to auth.yaml is never
    written over. A review branch leaves that to the merge.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved main on every attempt.
    """
    message = _message(f"issue {len(issued.tokens)} recovery tokens", actor)
    if branch:
        auth_settings.check_writable(crud)
        doc = _read(crud)
        doc[KEY] = issued.section
        return crud.put(CLASS, NAME, doc, actor, message, branch=branch)

    def _replace(doc: dict) -> bool:
        doc[KEY] = issued.section
        return True

    result = _update(crud, _replace, actor, message)
    return result if result is not None else PublishResult(changed=False)


def status(crud: GitCrud) -> SetStatus:
    """The current set's issue record and how many of its tokens are unused.

    Raises:
        AuthSettingsError: The file doesn't load.
    """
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


def _parse(token: str) -> tuple[str, str] | None:
    """The id and secret of a token this engine could have minted, else None."""
    parsed = parse_token(token, KIND)
    if parsed is None:
        return None
    token_id, secret = parsed
    if not _TOKEN_SHAPE.fullmatch(token_id) or not _SECRET_SHAPE.fullmatch(secret):
        return None
    return parsed


def token_id_of(token: str) -> str:
    """The id a submitted token names, for the audit trail, or empty when it is not a token."""
    parsed = _parse(token)
    return parsed[0] if parsed is not None else ""


def redeem(crud: GitCrud, token: str) -> Redeemed | None:
    """Burn *token* and open its session, or None when it is not an unused token of the set.

    The burn is a conditional commit (:func:`_update`), so two replicas redeeming one
    token at once cannot both win: the loser reads the doc again and finds it used.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """
    parsed = _parse(token)
    if parsed is None:
        return None
    token_id, secret = parsed
    marker = secrets.token_hex(16)
    burnt: list[Redeemed] = []

    def _burn(doc: dict) -> bool:
        burnt.clear()
        entries = _entries(doc)
        entry = entries.get(token_id)
        if entry is None or not token_matches(str(entry.get("hash", "")), secret):
            return False
        if entry.get("used_at"):
            return False
        entry.update({"used_at": datetime.now(UTC).isoformat(), "session": marker})
        doc[KEY]["tokens"][token_id] = entry
        burnt.append(Redeemed(token_id=token_id, marker=marker, remaining=_remaining(entries)))
        return True

    message = _message(f"burn recovery token {token_id}", subject(token_id))
    if _update(crud, _burn, subject(token_id), message) is None:
        return None
    return burnt[0]


def session_live(crud: GitCrud, token_id: str, marker: str) -> bool:
    """Whether the session *token_id* opened under *marker* is still the token's session.

    Raises:
        AuthSettingsError: The file doesn't load.
    """
    entry = _entries(_read(crud)).get(token_id)
    if not marker or entry is None:
        return False
    return hmac.compare_digest(str(entry.get("session", "")), marker)


def end_session(crud: GitCrud, token_id: str, actor: str) -> None:
    """End the session *token_id* opened. A token with none open, or no longer in the set, is left alone.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """

    def _end(doc: dict) -> bool:
        entry = _entries(doc).get(token_id)
        if entry is None or not entry.get("session"):
            return False
        doc[KEY]["tokens"][token_id] = {**entry, "session": ""}
        return True

    _update(crud, _end, actor, _message(f"end recovery token {token_id}'s session", actor))
