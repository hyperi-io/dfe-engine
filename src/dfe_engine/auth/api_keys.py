#  Project:      dfe-engine
#  File:         src/dfe_engine/auth/api_keys.py
#  Purpose:      YAML-backed API key store, and the hashed bearer tokens it shares
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""API key management for dfe-engine.

API keys use a prefix+short_token+long_token format:

    dfe_ak_{short_token}_{long_token}

- short_token: 8 hex chars stored plaintext for O(1) file lookup
- long_token:  64 hex chars (256 bits) stored as a SHA-384 hash ("sha384:{hex}",
  CNSA). Existing "sha256:" keys and 32-char tokens still verify.

The full key is shown exactly once -- at creation time. Only the hash is
persisted on disk. There is no way to reconstruct the full key from
stored metadata.

Keys may carry an optional ``expires_at`` (ISO-8601, normalised to UTC).
Expiry is enforced at verify() time, so an expired key stops working the
moment it lapses without any sweeper having to run. The file stays on disk
until an admin revokes it, which keeps the lapse visible in list().

Lookup strategy: filename is the key name. short_token is stored inside
the YAML for cross-file lookup during verify()/revoke().
"""

import builtins
import hashlib
import hmac
import os
import secrets
from collections.abc import Collection, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, Field
from scalo.logger import logger

from dfe_engine.auth.store_names import store_key
from dfe_engine.names import VALID_NAME
from dfe_engine.orgs.credential_lock import CredentialLock
from dfe_engine.yaml_utils import yaml_dump, yaml_load

_KEY_KIND = "ak"
KEY_PREFIX = f"dfe_{_KEY_KIND}"
_SHORT_BYTES = 4  # 4 bytes -> 8 hex chars
_LONG_BYTES = 32  # 32 bytes -> 64 hex chars, 256-bit secret


class UnreadableKeyFileError(RuntimeError):
    """API key files that do not load, so what they hold can't be told."""

    def __init__(self, files: list[str]) -> None:
        listed = ", ".join(f"'{name}'" for name in files)
        super().__init__(f"API key file {listed} does not load")


def mint_token(kind: str) -> tuple[str, str, str]:
    """Mint a ``dfe_{kind}_{short}_{long}`` bearer token.

    Args:
        kind: The two-letter kind the token names, ``ak`` for an API key.

    Returns:
        The short token (its plaintext id), the full token to show once, and the
        ``sha384:`` hash of its long token, the only part of the secret kept.
    """
    short_token = secrets.token_hex(_SHORT_BYTES)
    long_token = secrets.token_hex(_LONG_BYTES)
    token_hash = "sha384:" + hashlib.sha384(long_token.encode()).hexdigest()
    return short_token, f"dfe_{kind}_{short_token}_{long_token}", token_hash


def parse_token(token: str, kind: str) -> tuple[str, str] | None:
    """Split a ``dfe_{kind}_{short}_{long}`` token into its short and long tokens.

    Returns:
        ``(short_token, long_token)``, or None when *token* is not of that shape.
    """
    if not token:
        return None
    parts = token.split("_", maxsplit=3)
    if len(parts) != 4:
        return None
    prefix, named_kind, short_token, long_token = parts
    if prefix != "dfe" or named_kind != kind:
        return None
    return short_token, long_token


def token_matches(token_hash: str, long_token: str) -> bool:
    """Whether *long_token* hashes to *token_hash*, compared in constant time.

    New tokens are SHA-384 (CNSA). A ``sha256:`` hash from before still verifies,
    and any other algorithm never does.
    """
    algo, _, stored = token_hash.partition(":")
    if algo not in ("sha256", "sha384"):
        return False
    submitted = hashlib.new(algo, long_token.encode()).hexdigest()
    return hmac.compare_digest(submitted, stored)


def parse_expiry(value: str) -> datetime:
    """Parse an ISO-8601 expiry into an aware UTC datetime.

    Accepts a trailing ``Z`` and date-only values (midnight UTC). A naive
    value is read as UTC rather than local time, so the same string means the
    same instant on every host.

    Raises:
        ValueError: If the value is not a parseable ISO-8601 timestamp.
    """
    text = value.strip()
    if not text:
        raise ValueError("Invalid expires_at: empty value")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid expires_at: {value!r} is not ISO-8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class APIKey(BaseModel):
    """Stored metadata for an API key.

    The full plaintext long token is NEVER stored here -- only the hash.
    """

    name: str
    short_token: str
    key_hash: str  # "sha384:{hex}" (CNSA), legacy "sha256:{hex}" still verifies
    enabled: bool = True
    groups: list[str] = Field(default_factory=list)
    # The org the key's sessions are bound to, empty for none.
    org: str = ""
    description: str = ""
    created_at: str = ""
    expires_at: str | None = None  # ISO-8601 UTC, None = never expires

    def is_expired(self, now: datetime | None = None) -> bool:
        """True when the key carries an expiry that has already passed.

        An unparseable stored expiry counts as expired -- a corrupted or
        hand-edited value must not silently grant an unbounded key.
        """
        if not self.expires_at:
            return False
        try:
            expiry = parse_expiry(self.expires_at)
        except ValueError:
            return True
        return expiry <= (now or datetime.now(UTC))


class APIKeyStore:
    """YAML-backed store for API keys.

    Each key lives in its own ``{name}.yaml`` file inside ``keys_dir``.
    The directory is created at init time if it does not exist.
    """

    # One per folder for the process, and its file lock holds other engines off too.
    _locks: ClassVar[dict[Path, CredentialLock]] = {}

    def __init__(self, keys_dir: Path) -> None:
        self._keys_dir = Path(keys_dir)
        self._keys_dir.mkdir(parents=True, exist_ok=True)
        folder = self._keys_dir.resolve()
        self._lock = self._locks.setdefault(
            folder, CredentialLock(folder / ".lock", guards="the API keys")
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create(
        self,
        name: str,
        *,
        groups: builtins.list[str] | None = None,
        org: str = "",
        description: str = "",
        expires_at: str | None = None,
    ) -> tuple[APIKey, str]:
        """Create a new API key.

        Args:
            name: Unique human-readable key name (used as filename stem).
            groups: RBAC groups to associate with the key.
            org: The org the key's sessions are bound to, empty for none.
            description: Optional human-readable description.
            expires_at: Optional ISO-8601 expiry, normalised to UTC before
                storage. None (the default) means the key never expires.

        Returns:
            Tuple of (APIKey metadata, full_key_string). The full key is
            shown exactly once and cannot be recovered from metadata.

        Raises:
            ValueError: If a key with this name already exists, or if
                expires_at is unparseable or not in the future.
        """
        if not VALID_NAME.match(name):
            raise ValueError(f"Invalid API key name: {name!r}")
        expiry: str | None = None
        if expires_at is not None:
            parsed_expiry = parse_expiry(expires_at)
            if parsed_expiry <= datetime.now(UTC):
                raise ValueError(f"Invalid expires_at: {expires_at!r} is in the past")
            expiry = parsed_expiry.isoformat()
        with self._lock:
            key_file = self._keys_dir / f"{name}.yaml"
            if key_file.exists():
                raise ValueError(f"API key '{name}' already exists")

            short_token, full_key, key_hash = mint_token(_KEY_KIND)
            # A key is revoked by its short token, so no two share one.
            while self._find_by_short_token(short_token) is not None:
                short_token, full_key, key_hash = mint_token(_KEY_KIND)

            key_meta = APIKey(
                name=name,
                short_token=short_token,
                key_hash=key_hash,
                enabled=True,
                groups=groups or [],
                org=org,
                description=description,
                created_at=datetime.now(UTC).isoformat(),
                expires_at=expiry,
            )

            self._write(key_meta)
        return key_meta, full_key

    def remove_groups(
        self, name: str, groups: Collection[str]
    ) -> tuple[builtins.list[str], builtins.list[str]]:
        """Take *groups* off the named key, revoking it when it names no other.

        Args:
            name: The key.
            groups: The group names to take off.

        Returns:
            The names taken off and the names the key keeps. Both are empty where no key has this name.
        """
        with self._lock:
            key_meta = self.get(name)
            if key_meta is None:
                return [], []
            removed = [group for group in key_meta.groups if group in groups]
            kept = [group for group in key_meta.groups if group not in groups]
            if removed and kept:
                self._write(key_meta.model_copy(update={"groups": kept}))
            elif removed:
                (self._keys_dir / f"{key_meta.name}.yaml").unlink(missing_ok=True)
            return removed, kept

    def get(self, name: str) -> APIKey | None:
        """Read key metadata by name.

        Returns None if the key does not exist.
        """
        try:
            key_file = self._keys_dir / f"{store_key(name)}.yaml"
        except KeyError:
            return None
        if not key_file.exists():
            return None
        return self._load_key(key_file)

    def list(self) -> builtins.list[APIKey]:
        """Return all stored keys sorted by name.

        Raises:
            UnreadableKeyFileError: A file does not load, so the list would be short.
        """
        found = [*self._scan()]
        if damaged := [path.name for path, key in found if key is None]:
            raise UnreadableKeyFileError(damaged)
        return [key for _path, key in found if key is not None]

    def readable(self) -> builtins.list[APIKey]:
        """Every key whose file loads, sorted by name. The others are logged."""
        found = list(self._scan())
        if damaged := [path.name for path, key in found if key is None]:
            logger.warning("Left out API key files that do not load", files=damaged)
        return [key for _path, key in found if key is not None]

    def damaged(self) -> builtins.list[Path]:
        """The key files that do not load."""
        return [path for path, key in self._scan() if key is None]

    def verify(self, submitted_key: str) -> APIKey | None:
        """Verify a submitted API key.

        Parses the key format, locates the matching file by short_token,
        then performs a timing-safe hash comparison of the long token.

        Args:
            submitted_key: Full key string in ``dfe_ak_{short}_{long}`` format.

        Returns:
            APIKey metadata if valid, enabled and unexpired. None otherwise.
        """
        key_meta, _reason = self.verify_detailed(submitted_key)
        return key_meta

    def verify_detailed(self, submitted_key: str) -> tuple[APIKey | None, str]:
        """Verify a key and report why it failed.

        Same acceptance rules as :meth:`verify`; the extra reason exists so
        callers can audit-log *why* a key was rejected. Status checks
        (disabled/expired) run only AFTER the hash comparison proves the
        caller holds the real key, so a reason can never confirm the
        existence of a key the caller has not already got.

        Returns:
            ``(key_meta, "ok")`` on success, else ``(None, reason)`` where
            reason is one of ``malformed_key``, ``unknown_key``,
            ``invalid_key``, ``disabled_key``, ``expired_key``.
        """
        parsed = parse_token(submitted_key, _KEY_KIND)
        if parsed is None:
            return None, "malformed_key"

        short_token, long_token = parsed

        # Locate key file by scanning for matching short_token
        key_meta = self._find_by_short_token(short_token)
        if key_meta is None:
            return None, "unknown_key"

        if not token_matches(key_meta.key_hash, long_token):
            return None, "invalid_key"

        if not key_meta.enabled:
            return None, "disabled_key"

        if key_meta.is_expired():
            return None, "expired_key"

        return key_meta, "ok"

    def revoke(self, short_token: str) -> None:
        """Delete a key by its short_token.

        Args:
            short_token: The 8-char hex short token to look up.

        Raises:
            KeyError: If no key with this short_token exists.
        """
        with self._lock:
            key_meta = self._find_by_short_token(short_token)
            if key_meta is None:
                raise KeyError(f"No API key with short_token '{short_token}'")

            key_file = self._keys_dir / f"{key_meta.name}.yaml"
            key_file.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _write(self, key_meta: APIKey) -> None:
        # The name is the filename stem, so it stays out of the YAML body.
        data = key_meta.model_dump(exclude={"name"})
        yaml_dump(data, self._keys_dir / f"{key_meta.name}.yaml")

    def _load_key(self, path: Path) -> APIKey:
        """Load an APIKey from a YAML file.

        The key name is derived from the filename stem, not stored in YAML.
        """
        data: dict = yaml_load(path)
        data["name"] = path.stem
        return APIKey(**data)

    def _find_by_short_token(self, short_token: str) -> APIKey | None:
        """Scan all key files to find one matching the given short_token."""
        # One damaged file must not stop every other key from working.
        for _path, key_meta in self._scan():
            if (key_meta is not None) and (key_meta.short_token == short_token):
                return key_meta
        return None

    def _scan(self) -> Iterator[tuple[Path, APIKey | None]]:
        """Each key file with its key, or None where the file does not load."""
        # Not glob, which reads a folder that can't be listed as empty.
        try:
            names = os.listdir(self._keys_dir)
        except FileNotFoundError:
            names = []
        for name in sorted(names):
            if not name.endswith(".yaml"):
                continue
            path = self._keys_dir / name
            try:
                key_meta = self._load_key(path)
            except FileNotFoundError:
                continue  # revoked since the listing
            except Exception:  # a parse, a shape or a read failure all leave it unloadable
                key_meta = None
            yield path, key_meta
