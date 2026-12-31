#  Project:      dfe-engine
#  File:         secrets.py
#  Purpose:      The one entry point for secrets the engine mints (scalo.secrets)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The single entry point for secrets the engine MINTS - backend chosen by config.

The engine reads runtime config secrets from env (ESO or compose fills it). This module
is the WRITE interface for secrets the engine generates (the JWT signing key, the ClickHouse
service, org and group passwords, OIDC client secrets): they go to ``scalo.secrets``,
provider selected by ``settings.secrets``. ``file`` is the default, a directory on the
engine's volume, ``openbao``/``vault`` a
KV mount the deployment configures, and ``aws`` AWS Secrets Manager with every name
under the configured name prefix.

The engine never imports a backend SDK - scalo owns that (see docs/deployment/backing-services.md).
"""

import secrets as _stdlib_secrets
import string
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from scalo.crypto import TlsException
from scalo.logger import logger
from scalo.secrets import SecretsManager
from scalo.secrets.exceptions import (
    ProviderError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretPendingDeletionError,
)

from dfe_engine.settings import SecretsSettings

# Providers whose "path" is a real filesystem path - prefix with the configured root.
_ROOTED = {"file"}

# AWS finishes a forced delete in the background, so a write to that name waits up to 30s for it.
FORCED_DELETE_BACKOFF: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0)

# Letters and digits only, because shells, .env files and URL-form DSNs rewrite `$`, `-` and `_`
_MINT_ALPHABET = string.ascii_letters + string.digits
PASSWORD_LENGTH = 32
KEY_LENGTH = 64


def mint_value(length: int = PASSWORD_LENGTH) -> str:
    """A random string of letters and digits.

    Args:
        length: PASSWORD_LENGTH for a password, KEY_LENGTH for a signing key.

    Returns:
        The minted value.
    """
    return "".join(_stdlib_secrets.choice(_MINT_ALPHABET) for _ in range(length))


class SecretNameHeldError(ProviderError):
    """A deleted secret that has not finished deleting holds a name the engine reads or writes."""

    def __init__(self, provider: str, path: str, window_days: int) -> None:
        """Name the held secret, the remedy and the recovery window setting.

        Args:
            provider: The secrets provider that refused.
            path: The full name of the held secret.
            window_days: The recovery window the engine deletes with.
        """
        super().__init__(
            provider,
            f"secret {path!r} is scheduled for deletion, so its name stays taken until the "
            "deletion finishes. Restore the secret, or wait out its recovery window, then retry. "
            f"The engine deletes with DFE_ENGINE_SECRETS_RECOVERY_WINDOW_DAYS={window_days}, and 0 "
            "deletes with no recovery window",
        )


class DfeSecrets:
    """Provider-agnostic accessor for secrets the engine mints.

    ``put`` upserts (minted secrets rotate), ``create`` refuses to overwrite, ``get``
    returns the UTF-8 string and ``delete`` removes it. File-based providers store under
    the configured root, openbao under its KV mount and aws under the configured name
    prefix. A secret the engine creates on aws carries the configured tags.
    """

    def __init__(
        self,
        manager: SecretsManager,
        provider: str,
        root: str,
        mount: str = "",
        *,
        name_prefix: str = "",
        tags: dict[str, str] | None = None,
        recovery_window_days: int = 0,
        backoff: Sequence[float] = FORCED_DELETE_BACKOFF,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Bind a scalo manager to one provider.

        Args:
            manager: The scalo secrets manager holding the provider.
            provider: The provider every call goes to.
            root: The file provider's root directory.
            mount: The openbao KV mount.
            name_prefix: The aws name prefix.
            tags: Tags each secret the engine creates on aws carries.
            recovery_window_days: The aws delete window. With 0 a write waits out a forced
                delete of the same name, and with a window it refuses without waiting.
            backoff: The waits, in seconds, between write attempts on a name being deleted.
            sleep: Waits out one backoff step.
        """
        self._mgr = manager
        self._provider = provider
        self._root = root
        self._mount = mount
        self._name_prefix = name_prefix
        # OpenBao stores tags after the value, so a failed tag write would follow a stored secret.
        self._tags = dict(tags) if tags and provider == "aws" else None
        self._window_days = recovery_window_days
        self._backoff = tuple(backoff)
        self._sleep = sleep

    @property
    def provider(self) -> str:
        """The provider every call goes to, such as ``openbao`` or ``aws``."""
        return self._provider

    def _full(self, path: str) -> str:
        if self._provider in _ROOTED:
            return str(Path(self._root) / path)
        if self._provider in ("openbao", "vault") and self._mount:
            # openbao KV path = <kv-mount>/<path> (the provider inserts /data/ for KV v2)
            return f"{self._mount}/{path}"
        if self._provider == "aws":
            return f"{self._name_prefix}/{path}"
        return path

    def _write(self, full: str, write: Callable[[], object]) -> None:
        """Run *write*, waiting out a forced delete of *full* that AWS has not finished.

        Raises:
            SecretNameHeldError: The name is still being deleted once the backoff is spent,
                or a recovery window holds it.
        """
        # A windowed delete holds the name for days, so only a forced one is worth waiting out.
        waits = self._backoff if self._window_days == 0 else ()
        for wait in waits:
            try:
                write()
                return
            except SecretPendingDeletionError:
                self._sleep(wait)
        try:
            write()
        except SecretPendingDeletionError as exc:
            raise SecretNameHeldError(self._provider, full, self._window_days) from exc

    def _upsert(self, full: str, data: bytes) -> None:
        try:
            self._mgr.create_sync(full, data, tags=self._tags, provider=self._provider)
        except SecretAlreadyExistsError:
            self._mgr.update_sync(full, data, provider=self._provider)

    def put(self, path: str, value: str) -> None:
        """Create or update a secret (upsert)."""
        full = self._full(path)
        data = value.encode("utf-8")
        self._write(full, lambda: self._upsert(full, data))
        # scalo keeps an in-memory read cache that writes do not invalidate.
        # Clear it so a rotated secret is read fresh.
        self._mgr.clear_cache()

    def create(self, path: str, value: str) -> None:
        """Create a secret, leaving one already stored at *path* as it is.

        Raises:
            SecretAlreadyExistsError: A secret is already stored at *path*.
        """
        full = self._full(path)
        data = value.encode("utf-8")
        self._write(
            full,
            lambda: self._mgr.create_sync(full, data, tags=self._tags, provider=self._provider),
        )
        self._mgr.clear_cache()

    def get(self, path: str) -> str:
        """Fetch a secret as a string. Raises SecretNotFoundError if absent."""
        # openbao KV v2 wraps the value under a "value" field. file stores it raw.
        key = "value" if self._provider in ("openbao", "vault") else None
        full = self._full(path)
        try:
            stored = self._mgr.get_sync(full, key=key, provider=self._provider)
        except SecretPendingDeletionError as exc:
            raise SecretNameHeldError(self._provider, full, self._window_days) from exc
        return stored.decode("utf-8")

    def get_or_none(self, path: str) -> str | None:
        """Fetch a secret as a string, or None when nothing is stored at *path*.

        With no recovery window a secret still being deleted reads as gone, so the next
        write waits for its name rather than failing on its value.
        """
        try:
            return self.get(path)
        except SecretNotFoundError:
            return None
        except SecretNameHeldError:
            if self._window_days:
                raise
            return None

    def exists(self, path: str) -> bool:
        """Whether a secret is stored at *path*."""
        return self.get_or_none(path) is not None

    def ensure_directory(self, path: str) -> Path | None:
        """Create the directory *path* names on the ``file`` provider, owner-only.

        A reader that mounts one directory of the store, such as a compose subpath mount,
        needs it in place before the first secret is written there.

        Returns:
            The directory on ``file``, None on any other provider.
        """
        if self._provider not in _ROOTED:
            return None
        directory = Path(self._full(path))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return directory

    def delete(self, path: str) -> None:
        """Remove a secret (no error if it is already gone or already scheduled for deletion)."""
        with suppress(SecretNotFoundError, SecretPendingDeletionError):
            self._mgr.delete_sync(self._full(path), provider=self._provider)
        self._mgr.clear_cache()


MIRROR_PROVIDER = "kubernetes"
"""The scalo secrets provider that writes a mirror Secret's keys."""


def build_secret_mirror(
    secret_name: str, exception: TlsException | None = None
) -> SecretsManager | None:
    """The scalo secrets manager writing the mirror Secret *secret_name*, None when it is unset.

    A mirror is a Kubernetes Secret the engine copies some of its secrets into, one data
    key each, for a pod that cannot mount the engine's volume. It authenticates as the
    engine's own service account, in the engine's own namespace. Every read goes to the
    API server, so a Secret reset under it is seen on the next write.

    Args:
        secret_name: The mirror Secret, or empty for no mirror.
        exception: What the Kubernetes API server needs beyond cnsa2.
    """
    if not secret_name:
        return None
    section: dict[str, Any] = {"secret_name": secret_name}
    if exception is not None:
        section["tls"] = {"exception": exception.to_config()}
    return SecretsManager.from_config({MIRROR_PROVIDER: section, "cache": {"enabled": False}})


def mirror_put(mirror: SecretsManager, key: str, value: bytes) -> bool:
    """Write *value* to the mirror Secret's *key* where the Secret holds something else.

    Compared with the Secret itself, so a Secret reset or a write that failed earlier is
    caught up.

    Returns:
        True when the key was written.

    Raises:
        SecretsError: The Secret does not exist, the engine may not read or update it,
            or the API server could not be reached.
    """
    try:
        held = mirror.get_sync(key, provider=MIRROR_PROVIDER).data
    except SecretNotFoundError:
        held = None
    if held == value:
        return False
    if held is None:
        try:
            mirror.create_sync(key, value, provider=MIRROR_PROVIDER)
        except SecretAlreadyExistsError:
            mirror.update_sync(key, value, provider=MIRROR_PROVIDER)
    else:
        mirror.update_sync(key, value, provider=MIRROR_PROVIDER)
    return True


def mirror_remove(mirror: SecretsManager, key: str) -> bool:
    """Remove *key* from the mirror Secret, which stays in place.

    Returns:
        True when the Secret held the key.

    Raises:
        SecretsError: The Secret does not exist, the engine may not read or update it,
            or the API server could not be reached.
    """
    # A Secret that does not exist raises ProviderError, so SecretNotFoundError is the key.
    try:
        mirror.delete_sync(key, provider=MIRROR_PROVIDER)
    except SecretNotFoundError:
        return False
    return True


def _to_scalo_config(cfg: SecretsSettings) -> dict[str, Any]:
    """Map DFE SecretsSettings -> scalo.secrets from_config dict (file needs none)."""
    # Every read goes to the store, so a rotation or an outage shows on the next read.
    scfg: dict[str, Any] = {"cache": {"enabled": False}}
    if cfg.provider in ("openbao", "vault"):
        # AppRole in prod (role_id in config, the secret_id is itself a secret and
        # comes from the VAULT_SECRET_ID env, injected by ESO/infra - never config).
        # cfg.mount is the KV secrets mount (prefixes the path), NOT the auth mount.
        auth: dict[str, Any] = {"method": "approle" if cfg.role else "token"}
        if cfg.role:
            auth["role_id"] = cfg.role
        scfg["openbao"] = {"address": cfg.addr, "auth": auth}
        if cfg.tls_exception is not None:
            scfg["openbao"]["tls"] = {"exception": cfg.tls_exception.to_scalo().to_config()}
    elif cfg.provider == "aws":
        # Credentials come from the SDK chain (pod identity, profile or env), never config.
        aws: dict[str, Any] = {
            "region": cfg.region,
            "recovery_window_days": cfg.recovery_window_days,
        }
        if cfg.kms_key_id:
            aws["kms_key_id"] = cfg.kms_key_id
        scfg["aws"] = aws
    # "file" needs no config block (always available).
    return scfg


def build_secrets(cfg: SecretsSettings) -> DfeSecrets:
    """Build the DFE secrets accessor for the configured backend."""
    manager = SecretsManager.from_config(_to_scalo_config(cfg))
    return DfeSecrets(
        manager,
        provider=cfg.provider,
        root=cfg.path,
        mount=cfg.mount,
        name_prefix=cfg.name_prefix,
        tags=cfg.tags,
        recovery_window_days=cfg.recovery_window_days,
    )


def warn_on_aws_managed_key(cfg: SecretsSettings) -> None:
    """Warn when AWS secrets will be encrypted with the AWS managed key, not the deployment's own."""
    if cfg.provider == "aws" and not cfg.kms_key_id:
        logger.warning(
            "AWS secrets are encrypted with the AWS managed key: set DFE_ENGINE_SECRETS_KMS_KEY_ID "
            "to encrypt them with the deployment's own KMS key",
        )
