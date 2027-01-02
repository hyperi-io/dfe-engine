#  Project:      dfe-engine
#  File:         auth/recovery_tokens.py
#  Purpose:      Single-use recovery tokens, hashed in the deploy repo beside the break-glass hash
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Recovery tokens: the alternative to handing an operator the break-glass password.

An admin issues a set, typically at the end of setup, and sees each token once.
Each makes one admin through a recovery session
(:mod:`dfe_engine.api.recovery_session`), the same narrow session break-glass opens.
The hashes live in
the deploy repo beside the break-glass hash, so a set survives losing the engine,
the account store and the UI it exists to recover::

    # governance/settings/auth.yaml
    recovery_tokens:
      issued_at: "2026-12-19T02:00:00+00:00"
      issued_by: alice
      tokens:
        3f9a1c2e:                 # the token's id, its plaintext short token
          hash: sha384:...        # the only part of the secret kept

    # governance/settings/recovery_token_use.yaml
    3f9a1c2e:
      used_at: "2026-12-20T08:15:00+00:00"
      session: ""                 # the session it has open, cleared when that ends
      admin: ops                  # the one admin that session may make
      admin_at: "2026-12-20T08:16:00+00:00"

Use is kept in a file of its own, which a set waiting on review never changes, so
signing in with an old token can't put that review into conflict.

A session is bound to a username before it writes that admin
(:func:`bind_session`), which is what spends the token. Until then the token opens
again, the newer session replacing the older, so a sign-in whose answer was lost
costs nothing and one token still makes one admin.

A new set replaces the old one in one commit, so every old token and every session
one opened stops working at once. The admin who issues it is signed in and can
issue again if the printout is lost. The token format, hash and constant-time
compare are the API keys' (:func:`~dfe_engine.auth.api_keys.mint_token`).

While either file doesn't load, or the use file can't be written back, no token or
token session works. An earlier version of one could bring a spent token back, so
none is read. A token id is never used twice.
"""

import hmac
import re
import secrets
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from dfe_engine.auth import auth_settings
from dfe_engine.auth.api_keys import mint_token, parse_token, token_matches
from dfe_engine.auth.auth_settings import CLASS, NAME, AuthSettingsError
from dfe_engine.auth.password_reviews import PasswordFile
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import (
    DeployRepoBusyError,
    GitCrud,
    ResourceNotFoundError,
)
from dfe_engine.gitops.repo import GitopsUnavailableError, PublishResult
from dfe_engine.yaml_utils import yaml_keeps, yaml_load_scoped, yaml_load_string

KEY = "recovery_tokens"
USE_NAME = "recovery_token_use"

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
    """A signed-in token: its id, its session marker, and how many others are unspent."""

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


# The ``used_at`` of an entry that can't be read.
_UNREADABLE = "unreadable"


def _used(use: dict, token_id: str) -> dict:
    """What the use file holds for *token_id*, empty for a token never signed in with.

    An entry that can't be read counts as spent, with no session.
    """
    if token_id not in use:
        return {}
    entry = use[token_id]
    if isinstance(entry, dict) and entry.get("used_at"):
        return entry
    return {"used_at": _UNREADABLE}


def _spent(entry: dict) -> bool:
    """Whether the token of a use *entry* opens no further session: an admin is bound to it."""
    return bool(entry.get("admin")) or entry.get("used_at") == _UNREADABLE


def _remaining(entries: dict[str, dict], use: dict) -> int:
    return sum(1 for token_id in entries if not _spent(_used(use, token_id)))


def _read(crud: GitCrud, name: str = NAME) -> dict:
    """The auth settings doc, or the use file's with *name*. Absent reads as empty.

    Raises:
        AuthSettingsError: The file doesn't load.
        GitopsUnavailableError: The deploy repo isn't cloned.
    """
    try:
        doc = crud.get(CLASS, name)
    except ResourceNotFoundError:
        return {}
    except GitopsUnavailableError:
        raise
    except Exception:
        doc = None
    if not isinstance(doc, dict):
        # The parser's own error can quote the file, hashes included, so it isn't chained.
        cls = crud.resource_class(CLASS)
        raise AuthSettingsError(
            f"{cls.directory}/{name}{cls.suffix} in the deploy repo does not load"
        )
    return doc


def _read_use(crud: GitCrud) -> dict:
    """The use file, refused unless every entry can be matched to a token and written back.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
    """
    use = _read(crud, USE_NAME)
    if not use:
        _refuse_damaged_use(crud)
    # A token id YAML reads as a number matches no token, so its use would be lost.
    if not all(isinstance(key, str) for key in use) or not yaml_keeps(use):
        cls = crud.resource_class(CLASS)
        raise AuthSettingsError(
            f"{cls.directory}/{USE_NAME}{cls.suffix} in the deploy repo can't be changed: "
            "quote each token id, or fix the entry that can't be written back"
        )
    return use


def _refuse_damaged_use(crud: GitCrud) -> None:
    """Refuse a use file that reads as empty and isn't an empty mapping, since every token would look unused.

    Raises:
        AuthSettingsError: The file is there and holds no mapping.
    """
    cls = crud.resource_class(CLASS)
    rel = f"{cls.directory}/{USE_NAME}{cls.suffix}"
    try:
        with crud.reading():
            use = yaml_load_scoped(crud.repo_path / rel)
    except FileNotFoundError:
        return
    except OSError:
        use = None
    if not isinstance(use, dict):
        raise AuthSettingsError(f"{rel} in the deploy repo does not load")


def _message(summary: str, actor: str) -> str:
    return build_message(CommitContext(ctype="rbac", scope=NAME, summary=summary, actor=actor))


def _update(
    crud: GitCrud,
    change: Callable[[dict], bool],
    actor: str,
    message: str,
    *,
    branch: str = "",
) -> PublishResult | None:
    """Apply *change* to auth.yaml and commit it onto the revision it was read at.

    A commit another writer lands between the read and the push is never written
    over: the write is retried on the new head instead. *change* edits the doc in
    place and returns False to leave the file as it is. With *branch* the commit
    goes to that review branch, cut from the revision read.

    Returns:
        The commit, or None when *change* left the file alone.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """

    def _attempt() -> PublishResult | None:
        auth_settings.check_writable(crud)
        # Taken first, so a file a peer adds after the read finds no file is a conflict.
        revision = crud.head_revision()
        try:
            doc, revision = crud.get_with_revision(CLASS, NAME)
        except ResourceNotFoundError:
            doc = {}
        if not change(doc):
            return None
        return crud.put(CLASS, NAME, doc, actor, message, base_revision=revision, branch=branch)

    return crud.retry_on_conflict(_attempt)


def _update_use(
    crud: GitCrud,
    change: Callable[[dict[str, dict], dict], bool],
    actor: str,
    message: str,
) -> PublishResult | None:
    """Apply *change* to the use file, conditional on the revision the set was read at.

    *change* takes the current set's entries and the use doc, which it edits in
    place, and returns False to leave the file as it is.

    Raises:
        AuthSettingsError: Either file doesn't load.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """

    def _attempt() -> PublishResult | None:
        try:
            doc, revision = crud.get_with_revision(CLASS, NAME)
        except ResourceNotFoundError:
            return None
        except GitopsUnavailableError:
            raise
        except Exception:
            doc = None
        if not isinstance(doc, dict):
            # The parser's own error can quote the file, hashes included, so it isn't chained.
            raise AuthSettingsError(f"{auth_settings.path(crud)} in the deploy repo does not load")
        use = _read_use(crud)
        if not change(_entries(doc), use):
            return None
        return crud.put(CLASS, USE_NAME, use, actor, message, base_revision=revision)

    return crud.retry_on_conflict(_attempt)


def taken_ids(crud: GitCrud) -> set[str]:
    """Every token id the deploy repo has used: the current set's and each one signed in with.

    Raises:
        AuthSettingsError: Either file doesn't load.
    """
    return set(_entries(_read(crud))) | set(_read_use(crud))


def new_set(count: int, actor: str, *, taken: Collection[str] = ()) -> IssuedSet:
    """Mint *count* tokens and the section that holds their hashes, committing nothing.

    No token gets an id in *taken* (:func:`taken_ids`).

    Raises:
        ValueError: *count* is out of range.
    """
    if not 1 <= count <= MAX_SET:
        raise ValueError(f"A recovery token set holds 1 to {MAX_SET} tokens, not {count}")
    entries: dict[str, dict] = {}
    tokens: list[str] = []
    while len(tokens) < count:
        token_id, token, token_hash = mint_token(KIND)
        if token_id in entries or token_id in taken:
            continue
        entries[token_id] = {"hash": token_hash}
        tokens.append(token)
    issued_at = datetime.now(UTC).isoformat()
    section = {"issued_at": issued_at, "issued_by": actor, "tokens": entries}
    return IssuedSet(tokens=tokens, issued_at=issued_at, section=section)


def write_set(crud: GitCrud, issued: IssuedSet, actor: str, *, branch: str = "") -> PublishResult:
    """Commit *issued* in place of the current set, revoking it, to main or to a review *branch*.

    The commit is conditional on main or on a review branch, so it never carries an
    auth.yaml older than a peer's change. A use file no token could be spent in
    refuses the set, which would revoke a working one.

    Raises:
        AuthSettingsError: Either file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved main on every attempt, or one of the
            set's ids is taken.
    """
    message = _message(f"issue {len(issued.tokens)} recovery tokens", actor)

    def _replace(doc: dict) -> bool:
        taken = set(_entries(doc)) | set(_read_use(crud))
        if taken & set(issued.section["tokens"]):
            raise DeployRepoBusyError("A new token's id was taken: issue the set again")
        doc[KEY] = issued.section
        return True

    result = _update(crud, _replace, actor, message, branch=branch)
    return result if result is not None else PublishResult(changed=False)


def status(crud: GitCrud) -> SetStatus:
    """The current set's issue record and how many of its tokens have made no admin.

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
        remaining=_remaining(entries, _read_use(crud)),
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
    """Open *token*'s session, or None when it is not an unspent token of the set.

    The session is a conditional commit (:func:`_update_use`), and one token has one:
    signing in with it again stops the older session.

    Raises:
        AuthSettingsError: The file doesn't load or can't be written back.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """
    parsed = _parse(token)
    if parsed is None:
        return None
    token_id, secret = parsed
    marker = secrets.token_hex(16)
    opened: list[Redeemed] = []

    def _open(entries: dict[str, dict], use: dict) -> bool:
        opened.clear()
        entry = entries.get(token_id)
        if entry is None or not token_matches(str(entry.get("hash", "")), secret):
            return False
        if _spent(_used(use, token_id)):
            return False
        use[token_id] = {"used_at": datetime.now(UTC).isoformat(), "session": marker}
        left = _remaining(entries, use) - 1
        opened.append(Redeemed(token_id=token_id, marker=marker, remaining=left))
        return True

    message = _message(f"sign in with recovery token {token_id}", subject(token_id))
    if _update_use(crud, _open, subject(token_id), message) is None:
        return None
    return opened[0]


def session_live(crud: GitCrud, token_id: str, marker: str) -> bool:
    """Whether the session *token_id* opened under *marker* is still the token's session.

    A token the current set doesn't hold has none.

    Raises:
        AuthSettingsError: Either file doesn't load.
    """
    if not marker or token_id not in _entries(_read(crud)):
        return False
    return _holds(_used(_read_use(crud), token_id), marker)


def _holds(entry: dict, marker: str) -> bool:
    """Whether *entry*'s open session is the one *marker* names."""
    held = str(entry.get("session", ""))
    return bool(held) and hmac.compare_digest(held.encode(), marker.encode())


def bound_admin(crud: GitCrud, token_id: str) -> str:
    """The username *token_id*'s session is bound to, empty when it is bound to none.

    Raises:
        AuthSettingsError: The use file doesn't load.
    """
    return str(_used(_read_use(crud), token_id).get("admin") or "")


def bind_session(
    crud: GitCrud, token_id: str, marker: str, username: str, actor: str
) -> str | None:
    """Bind the session to the one admin it may make, in a commit made before that admin is.

    A call for the name already bound commits again, so a replica that can't push
    makes no admin, and two replicas can't bind one session to two names.

    Returns:
        The name the session is bound to: *username*, or the one an earlier call bound.
        None when the session has ended.

    Raises:
        AuthSettingsError: Either file doesn't load.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """
    bound: list[str] = []

    def _bind(entries: dict[str, dict], use: dict) -> bool:
        bound.clear()
        entry = _used(use, token_id)
        if token_id not in entries or not _holds(entry, marker):
            return False
        name = str(entry.get("admin") or username)
        bound.append(name)
        if name != username:
            return False
        use[token_id] = {**entry, "admin": name, "admin_at": datetime.now(UTC).isoformat()}
        return True

    message = _message(f"bind recovery token {token_id}", actor)
    _update_use(crud, _bind, actor, message)
    return bound[0] if bound else None


def end_session(crud: GitCrud, token_id: str, actor: str) -> bool:
    """End the session *token_id* opened.

    Returns:
        Whether this call ended it. One caller alone is told True, so a token with
        none open, or no longer in the set, answers False.

    Raises:
        AuthSettingsError: Either file doesn't load.
        DeployRepoBusyError: Other writes moved the deploy repo on every attempt.
    """

    def _end(entries: dict[str, dict], use: dict) -> bool:
        entry = _used(use, token_id)
        if token_id not in entries or not entry.get("session"):
            return False
        # Stamped, or two replicas make the same commit and both read it as their own.
        use[token_id] = {**entry, "session": "", "ended_at": datetime.now(UTC).isoformat()}
        return True

    message = _message(f"end recovery token {token_id}'s session", actor)
    return _update_use(crud, _end, actor, message) is not None
