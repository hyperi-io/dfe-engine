#  Project:      dfe-engine
#  File:         auth/oidc/sync.py
#  Purpose:      OIDC group sync runner for API-mode providers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""OIDC group sync runner.

Fetches all groups from a provider's API and upserts them into the local
GroupStore.  Only providers with ``groups.mode == "api"`` and
``enabled == True`` are processed.  A stored group is updated only when it is
already linked to the provider group, through this provider or one bound to it.
A name match alone links nothing, because a directory's display names are not
unique and its users may choose them.

Usage::

    from dfe_engine.auth.oidc.sync import sync_provider

    result = await sync_provider("my-provider", provider_registry, group_store)
    # {"created": 3, "updated": 1, "total": 4, "groups_skipped": 0, "error": None,
    #  "skipped": None, "status": "ok"}
"""

import functools
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.auth.groups import GroupExistsError, identifier_holder
from dfe_engine.auth.membership import linked_providers
from dfe_engine.auth.oidc.adapters.base import (
    DirectoryCredentialError,
    DirectoryCredentialUnreadableError,
    DirectoryForeignLinkError,
    DirectoryNotConfiguredError,
    DirectoryPageError,
    DirectoryPageLimitError,
    DirectoryTokenRequestError,
    NoDirectoryApiError,
    NoDirectoryListingError,
)
from dfe_engine.auth.oidc.credential_env import unreadable_credential_message
from dfe_engine.auth.oidc.models import PARTIAL_SYNC_PREFIX, FixedSyncStatus
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.http_errors import (
    credential_failure_message,
    describe_http_error,
    http_failure_message,
)
from dfe_engine.names import VALID_NAME
from dfe_engine.yaml_utils import YAMLError

if TYPE_CHECKING:
    from dfe_engine.auth.groups import GroupStore
    from dfe_engine.auth.oidc.adapters.base import OIDCGroupAdapter
    from dfe_engine.auth.oidc.models import GroupInfo
    from dfe_engine.auth.oidc.registry import OIDCProviderRegistry
    from dfe_engine.secrets import DfeSecrets

SYNC_GROUPS_SKIPPED = "auth_oidc_sync_groups_skipped_total"
SYNC_SCHEDULED_RUNS = "auth_oidc_sync_scheduled_runs_total"

SyncOutcome = Literal["ok", "partial", "error", "not_configured", "user_token", "skipped"]
"""How one sync run ended, as a sync result's ``status`` field.

- ``ok``: every group synced.
- ``partial``: some groups were left unsynced.
- ``error``: the run failed, including when the secret store holding the credential
  did not answer or refused access.
- ``not_configured``: the provider has no credential to read its directory with.
- ``user_token``: the provider reads each login's groups with the user's own token
  and has no directory to sync, which is a Google provider's default.
- ``skipped``: the provider is disabled or not in api mode.
"""

SYNC_NOT_CONFIGURED: FixedSyncStatus = "not_configured"
"""The ``last_sync_status`` of a provider whose directory credential is not configured."""

SYNC_USER_TOKEN: FixedSyncStatus = "user_token"  # noqa: S105, RUF100 - a sync status name
"""The ``last_sync_status`` of a provider that reads each login's groups with the user's own token."""

NOT_CONFIGURED_MESSAGE = (
    "The directory credential is not configured, so no groups were synced; "
    "configure it on the provider and sync again"
)
"""What a provider's ``sync_error`` and a sync's ``skipped`` say when there is no credential to list with."""

NO_DIRECTORY_MESSAGE = (
    "Each login reads that user's groups with their own token, so there is no directory to sync"
)
"""What a sync's ``skipped`` says for a provider with no directory listing. Its ``sync_error`` stays empty."""

_DIRECTORY_API = "The directory API"


def _token_failure_message(exc: BaseException, *, service: str) -> str:
    """What a failed directory token request says: the token endpoint's owner, never the directory API."""
    if describe_http_error(exc).get("status") == 429:
        return f"{service} is throttling token requests (HTTP 429); retry shortly"
    return http_failure_message(exc, service=service)


def _listing_failure_message(exc: BaseException) -> str:
    """What the provider record and the API answer say about a failed listing, never the IdP's own text."""
    match exc:
        case NoDirectoryApiError():
            return (
                "This provider type has no directory API to list groups from; "
                "set groups.mode to token_claim"
            )
        case DirectoryCredentialUnreadableError(refused=refused):
            return unreadable_credential_message(credential="directory credential", refused=refused)
        case DirectoryTokenRequestError(service=service):
            return _token_failure_message(exc.__cause__ or exc, service=service)
        case DirectoryCredentialError():
            return credential_failure_message(service=_DIRECTORY_API)
        case DirectoryPageLimitError(pages=pages):
            return (
                f"{_DIRECTORY_API} was still handing out pages after {pages}, so the "
                "listing was abandoned; the engine log has the reason"
            )
        case DirectoryPageError():
            return (
                f"{_DIRECTORY_API} answered a listing page that was not a list of groups; "
                "the engine log has the reason"
            )
        case DirectoryForeignLinkError():
            return (
                f"{_DIRECTORY_API} linked its next listing page on another origin, so the "
                "listing was abandoned before the credential left the directory's host. "
                "The engine log names both origins"
            )
        case _:
            return http_failure_message(exc, service=_DIRECTORY_API)


SyncSkipReason = Literal[
    "invalid_name", "stored_unloadable", "name_taken", "provider_mismatch", "no_id", "write_failed"
]
"""Why the sync left a provider group unsynced.

- ``invalid_name``: its email, name or id makes no valid group name: empty, over 128
  characters, or not starting with a letter or digit.
- ``stored_unloadable``: a stored group that does not load already holds its name.
- ``name_taken``: a stored group holds its name and is not linked to it: the stored
  group carries no ``source_id``, or another provider group's id. Also a group whose
  name is a stored group's ``source_id`` or whose id is a stored group's name, since an
  API key resolves a group identifier by name, then by id.
- ``provider_mismatch``: a stored group carries its id but is linked to another
  provider, one ``auth.source_provider_bindings`` does not join to this one, and that
  provider keeps it, whatever the stored group is called.
- ``no_id``: the provider gave it no id, and only the id links a stored group to it.
- ``write_failed``: the store refused or could not take the group, such as a
  description YAML cannot carry or a volume that is full or read-only.
"""

# The provider's last_sync_status names each reason that skipped a group.
_SKIP_STATUS: dict[SyncSkipReason, str] = {
    "stored_unloadable": "their stored copy does not load",
    "invalid_name": "their identifier makes no valid group name",
    "name_taken": "their name is held by a group not linked to them",
    "provider_mismatch": "their stored copy is linked to another provider",
    "no_id": "they carry no id to link them by",
    "write_failed": "the store could not write them",
}

STORE_FAILURE_MESSAGE = (
    "The group store failed while the groups were written, so the sync stopped part way; "
    "the engine log has the reason"
)
"""What a provider's ``sync_error`` and a sync's ``error`` say when the sync failed after it had listed the directory."""


class SyncMetrics:
    """The OIDC group sync's instruments, or a no-op set when no backend is wired.

    Args:
        manager: a scalo ``MetricsManager`` (anything exposing ``counter``). ``None``
            means no backend, and every record method returns without doing anything.
    """

    def __init__(self, manager: Any | None = None) -> None:
        self._manager = manager
        if manager is None:
            return
        self._skipped = manager.counter(
            SYNC_GROUPS_SKIPPED,
            "Provider groups an OIDC group sync left unsynced",
            ["reason"],
        )
        self._scheduled_runs = manager.counter(
            SYNC_SCHEDULED_RUNS,
            "OIDC group syncs the background scheduler ran, by provider and outcome",
            ["outcome", "provider"],
        )

    def scheduled_run(self, *, outcome: SyncOutcome, provider: str) -> None:
        """Record one sync the background scheduler ran."""
        if self._manager is None:
            return
        self._scheduled_runs.labels(outcome=outcome, provider=provider).inc()

    def skipped(self, reason: SyncSkipReason) -> None:
        """Record a provider group one sync run left unsynced."""
        if self._manager is None:
            return
        self._skipped.labels(reason=reason).inc()


def _safe_name(value: str) -> str:
    """Convert a group email, name or ID to a safe filename stem.

    Lowercases the value and replaces any characters that are not
    alphanumeric, hyphens, underscores, or dots with a hyphen.
    Collapses consecutive hyphens and strips leading/trailing hyphens.
    """
    slug = value.lower()
    slug = re.sub(r"[^a-z0-9._-]", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug)
    return slug.strip("-")


@dataclass(slots=True)
class _Tally:
    """What one sync run has done so far, kept outside the run so a failure part way still reports it."""

    created: int = 0
    updated: int = 0
    skips: dict[SyncSkipReason, int] = field(default_factory=lambda: dict.fromkeys(_SKIP_STATUS, 0))


def _write_failed(
    *, exc: Exception, group_id: str, metrics: SyncMetrics, provider_name: str, tally: _Tally
) -> None:
    """Count one provider group the store could not write, naming the failure's class and never its text."""
    logger.warning(
        "OIDC group sync skipped a group the store could not write",
        group_id=group_id,
        provider=provider_name,
        reason="write_failed",
        **describe_http_error(exc),
    )
    metrics.skipped("write_failed")
    tally.skips["write_failed"] += 1


# Two syncs applying at once would each find the other's new group missing and race to create it.
# SHORTCUT: one lock per process, so two engine replicas still apply at the same time. Move to a ClickHouse lease shaped like schema/lock.py when HPA deployments share a group store.
_APPLY_LOCK = threading.Lock()


def _apply_groups(
    *,
    group_store: GroupStore,
    metrics: SyncMetrics,
    own_stamps: frozenset[str],
    provider_name: str,
    remote_groups: list[GroupInfo],
    tally: _Tally,
) -> None:
    """Upsert *remote_groups* into *group_store*, adding what happened to *tally*.

    A group the store cannot write is skipped as ``write_failed`` and the rest carry on.
    Any other store failure ends the run, with *tally* holding what was done before it.
    Blocking: each group is a file read, write and fsync, so call it off the event loop.
    """
    with _APPLY_LOCK:
        _upsert_groups(
            group_store=group_store,
            metrics=metrics,
            own_stamps=own_stamps,
            provider_name=provider_name,
            remote_groups=remote_groups,
            tally=tally,
        )


def _upsert_groups(
    *,
    group_store: GroupStore,
    metrics: SyncMetrics,
    own_stamps: frozenset[str],
    provider_name: str,
    remote_groups: list[GroupInfo],
    tally: _Tally,
) -> None:
    """The body of :func:`_apply_groups`, run under its lock."""
    # A directory rename changes the name a group is keyed on, never its id, so the link finds it.
    linked_by_id: dict[str, list[str]] = {}
    # The first stored group, by name, carrying each id under a provider that is not ours.
    foreign_by_id = {}
    # Every stored group plus each this run creates, for the name and id a new group may not take.
    known = group_store.list()
    for stored in known:
        if stored.source_id and stored.source_provider in own_stamps:
            linked_by_id.setdefault(stored.source_id, []).append(stored.name)
        elif stored.source_id:
            foreign_by_id.setdefault(stored.source_id, stored)
    skips = tally.skips

    for group_info in remote_groups:
        # Only the id links a stored group to a provider group, so a group with none is skipped.
        if not group_info.id:
            metrics.skipped("no_id")
            skips["no_id"] += 1
            continue
        linked_names = linked_by_id.get(group_info.id)
        if linked_names:
            try:
                for linked_name in linked_names:
                    group_store.update(linked_name, description=group_info.description)
            except (OSError, YAMLError) as exc:
                _write_failed(
                    exc=exc,
                    group_id=group_info.id,
                    metrics=metrics,
                    provider_name=provider_name,
                    tally=tally,
                )
                continue
            tally.updated += 1
            continue
        # Another provider's group already carries the id, whatever its name, so creating one would make two.
        foreign = foreign_by_id.get(group_info.id)
        if foreign is not None:
            logger.warning(
                "OIDC group sync skipped a group linked to another provider",
                group=foreign.name,
                linked_provider=foreign.source_provider,
                provider=provider_name,
                reason="provider_mismatch",
            )
            metrics.skipped("provider_mismatch")
            skips["provider_mismatch"] += 1
            continue
        # Determine a stable filename-safe group name.
        # Prefer email (most stable for Google/Entra), fall back to name, then id.
        raw_key = group_info.email or group_info.name or group_info.id
        group_name = _safe_name(raw_key)
        if not VALID_NAME.match(group_name):
            logger.warning(
                "OIDC group sync skipped a group whose identifier makes no valid group name",
                provider=provider_name,
                group_id=group_info.id,
            )
            metrics.skipped("invalid_name")
            skips["invalid_name"] += 1
            continue

        existing = group_store.get(group_name)
        if existing is None:
            # An API key resolves a group by name, then by id, so neither may be another group's other one.
            holder = identifier_holder(
                exclude=group_name, groups=known, name=group_name, source_id=group_info.id
            )
            if holder is not None:
                logger.warning(
                    "OIDC group sync skipped a group whose name or id is another group's id or name",
                    group=group_name,
                    group_id=group_info.id,
                    held_by=holder.name,
                    provider=provider_name,
                )
                metrics.skipped("name_taken")
                skips["name_taken"] += 1
                continue
            if any(group.name.lower() == group_name for group in known):
                logger.warning(
                    "OIDC group sync skipped a group whose name another group holds in another case",
                    group=group_name,
                    provider=provider_name,
                )
                metrics.skipped("name_taken")
                skips["name_taken"] += 1
                continue
            try:
                created_group = group_store.create(
                    description=group_info.description,
                    name=group_name,
                    roles=[],
                    source_id=group_info.id,
                    source_provider=provider_name,
                )
            except GroupExistsError:
                # A stored group that does not load holds the name. The store counts the file.
                logger.warning(
                    "OIDC group sync skipped a group whose stored copy does not load",
                    group=group_name,
                    provider=provider_name,
                )
                metrics.skipped("stored_unloadable")
                skips["stored_unloadable"] += 1
                continue
            except (OSError, SavedObjectsLeftError, YAMLError) as exc:
                # A deleted group still holding the name is tried again by the next sync.
                _write_failed(
                    exc=exc,
                    group_id=group_info.id,
                    metrics=metrics,
                    provider_name=provider_name,
                    tally=tally,
                )
                continue
            known.append(created_group)
            linked_by_id[group_info.id] = [group_name]
            tally.created += 1
            continue

        # Every group linked to the id, under any provider, was found above, so this is a name match.
        # A name match is no link: only the IdP group's own id links a group, and a user cannot choose that.
        logger.warning(
            "OIDC group sync skipped a group whose name is held by a group not linked to it",
            group=group_name,
            group_id=group_info.id,
            provider=provider_name,
        )
        metrics.skipped("name_taken")
        skips["name_taken"] += 1

    if skips["no_id"]:
        # One line per run: without an id there is nothing stable to name each group by.
        logger.warning(
            "OIDC group sync skipped groups with no id",
            provider=provider_name,
            count=skips["no_id"],
        )


async def sync_provider(
    provider_name: str,
    provider_registry: OIDCProviderRegistry,
    group_store: GroupStore,
    adapter: OIDCGroupAdapter | None = None,
    secrets: DfeSecrets | None = None,
    metrics: SyncMetrics | None = None,
    bindings: Mapping[str, str] | None = None,
) -> dict:
    """Run group sync for a single OIDC provider.

    Fetches all groups from the provider's API and upserts them into
    *group_store*.  A stored group linked to the provider group (its
    ``source_id`` is the group's id and its ``source_provider`` this provider,
    or one *bindings* joins to it) has its description updated, and keeps its
    name, roles and stamp.  It is found by that link whatever its name, so a
    group the directory renamed is updated, not created a second time.
    A stored group carrying the id under any other provider is left untouched,
    whatever its name, and counted as ``provider_mismatch``, so a sync never moves
    a group between providers or creates a second group carrying the id.
    Otherwise the group's name decides: a stored group of that name with no link is
    left untouched and counted as ``name_taken``: linking one is an admin's act.
    New groups are created with empty roles, linked to the provider group, unless the
    name is another group's ``source_id`` or the id another group's name, which also
    counts as ``name_taken``.

    Args:
        provider_name: Name of the provider in *provider_registry*.
        provider_registry: Registry to look up and update provider config.
        group_store: Store to upsert group records into.
        adapter: Optional adapter override, primarily for testing.  When
            ``None`` the adapter is resolved via ``get_adapter(provider)``.
        secrets: The DfeSecrets interface the directory credential resolves through
            when the adapter is built here.
        metrics: Where each group left unsynced is counted. ``None`` counts nothing.
        bindings: ``auth.source_provider_bindings``. A group stamped with a name
            bound to this provider, either way round, is this provider's.

    Returns:
        A dict with keys:

        - ``created`` (int): number of new groups created.
        - ``updated`` (int): number of existing groups updated.
        - ``total`` (int): total groups processed.
        - ``groups_skipped`` (int): groups left unsynced, one :data:`SyncSkipReason`
          each. Non-zero makes the provider's ``last_sync_status`` partial.
        - ``error`` (str | None): error message if the sync failed.
        - ``skipped`` (str | None): reason string if the provider was skipped, including
          :data:`NOT_CONFIGURED_MESSAGE` when it has no directory credential and
          :data:`NO_DIRECTORY_MESSAGE` when it has no directory to list.
        - ``status`` (:data:`SyncOutcome`): how the run ended. Callers key on this,
          never on the text of ``error`` or ``skipped``.
    """
    # Resolve provider config
    provider = provider_registry.get(provider_name)
    if provider is None:
        return {
            "created": 0,
            "updated": 0,
            "total": 0,
            "groups_skipped": 0,
            "error": f"Provider '{provider_name}' not found",
            "skipped": None,
            "status": "error",
        }

    # Skip disabled providers
    if not provider.enabled:
        logger.debug("OIDC sync skipped -- provider disabled", provider=provider_name)
        return {
            "created": 0,
            "updated": 0,
            "total": 0,
            "groups_skipped": 0,
            "error": None,
            "skipped": "disabled",
            "status": "skipped",
        }

    # Skip non-API mode providers
    if provider.groups.mode != "api":
        mode = provider.groups.mode
        logger.debug(
            "OIDC sync skipped -- mode is not api",
            provider=provider_name,
            mode=mode,
        )
        return {
            "created": 0,
            "updated": 0,
            "total": 0,
            "groups_skipped": 0,
            "error": None,
            "skipped": f"mode is '{mode}'",
            "status": "skipped",
        }

    # Resolve adapter (lazy import to avoid circular dependency at module level)
    if adapter is None:
        from dfe_engine.auth.oidc.adapters import get_adapter

        adapter = get_adapter(provider, secrets=secrets)

    try:
        remote_groups = await adapter.list_all_groups()
    except NoDirectoryListingError:
        # The stamp keeps the scheduler from listing again until the next interval.
        logger.debug("OIDC group sync skipped -- no directory to list", provider=provider_name)
        provider_registry.update(
            provider_name,
            last_sync_at=datetime.now(UTC).isoformat(),
            last_sync_status=SYNC_USER_TOKEN,
            sync_error="",
        )
        return {
            "created": 0,
            "updated": 0,
            "total": 0,
            "groups_skipped": 0,
            "error": None,
            "skipped": NO_DIRECTORY_MESSAGE,
            "status": "user_token",
        }
    except DirectoryNotConfiguredError:
        # The stamp keeps the scheduler from listing again until the next interval.
        logger.info("OIDC group sync skipped -- no directory credential", provider=provider_name)
        provider_registry.update(
            provider_name,
            last_sync_at=datetime.now(UTC).isoformat(),
            last_sync_status=SYNC_NOT_CONFIGURED,
            sync_error=NOT_CONFIGURED_MESSAGE,
        )
        return {
            "created": 0,
            "updated": 0,
            "total": 0,
            "groups_skipped": 0,
            "error": None,
            "skipped": NOT_CONFIGURED_MESSAGE,
            "status": "not_configured",
        }
    except Exception as exc:
        # The provider record and the API answer carry this, so the IdP's own text stays out.
        error_msg = _listing_failure_message(exc)
        logger.warning(
            "OIDC group sync failed",
            operation="list_all_groups",
            provider=provider_name,
            **describe_http_error(exc),
        )
        provider_registry.update(
            provider_name,
            last_sync_at=datetime.now(UTC).isoformat(),
            last_sync_status="error",
            sync_error=error_msg,
        )
        return {
            "created": 0,
            "updated": 0,
            "total": 0,
            "groups_skipped": 0,
            "error": error_msg,
            "skipped": None,
            "status": "error",
        }

    metrics = metrics if metrics is not None else SyncMetrics()
    tally = _Tally()
    try:
        await run_blocking(
            functools.partial(
                _apply_groups,
                group_store=group_store,
                metrics=metrics,
                own_stamps=linked_providers([provider_name], bindings or {}),
                provider_name=provider_name,
                remote_groups=remote_groups,
                tally=tally,
            )
        )
    except Exception as exc:
        # A failure the per-group handling does not cover still ends in a recorded run.
        logger.warning(
            "OIDC group sync failed",
            operation="write_groups",
            provider=provider_name,
            **describe_http_error(exc),
        )
        provider_registry.update(
            provider_name,
            last_sync_at=datetime.now(UTC).isoformat(),
            last_sync_status="error",
            sync_error=STORE_FAILURE_MESSAGE,
        )
        return {
            "created": tally.created,
            "updated": tally.updated,
            "total": tally.created + tally.updated,
            "groups_skipped": sum(tally.skips.values()),
            "error": STORE_FAILURE_MESSAGE,
            "skipped": None,
            "status": "error",
        }

    total = tally.created + tally.updated
    skipped = sum(tally.skips.values())
    outcome: SyncOutcome = "partial" if skipped else "ok"
    status = "ok"
    if skipped:
        why = "; ".join(text for reason, text in _SKIP_STATUS.items() if tally.skips[reason])
        status = f"{PARTIAL_SYNC_PREFIX}{skipped} of {len(remote_groups)} groups skipped, {why}"

    # Update provider sync metadata
    provider_registry.update(
        provider_name,
        last_sync_at=datetime.now(UTC).isoformat(),
        last_sync_status=status,
        sync_error="",
    )

    logger.info(
        "OIDC group sync complete",
        provider=provider_name,
        created=tally.created,
        updated=tally.updated,
        total=total,
        groups_skipped=skipped,
    )

    return {
        "created": tally.created,
        "updated": tally.updated,
        "total": total,
        "groups_skipped": skipped,
        "error": None,
        "skipped": None,
        "status": outcome,
    }
