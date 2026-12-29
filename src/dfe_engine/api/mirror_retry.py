#  Project:      dfe-engine
#  File:         api/mirror_retry.py
#  Purpose:      Retry a refused mirror Secret write, and what a credential lock timeout stopped
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Retry a mirror Secret the Kubernetes API refused, until it takes the write.

What the credential lock stopped, a bearer secret sync or a create's put-back, is run
again here too.

The mirrors are otherwise written only at startup and on a change, so one refused
write would leave a revoked ingest token accepted until the next change. Each retry
is the whole sync from the registry, never the failed write again, which could put
back a token revoked since. It takes the write turn, so no API write lands under it.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from scalo.concurrency import run_blocking
from scalo.secrets import SecretsError

from dfe_engine.api.write_turn import background_write_turn
from dfe_engine.governance.ch.trigger import ReconcileMetrics, ReconcileTrigger
from dfe_engine.kube_health import KubeUse, kube_health
from dfe_engine.orgs.ingest_tokens import sync_bearer_tokens

RETRY_INITIAL_SECONDS = 5.0
RETRY_MAX_SECONDS = 60.0
"""The longest wait between retries, so an API that is back is written within about a minute."""

_MIRRORS: frozenset[KubeUse] = frozenset({"alert_destination_mirror", "bearer_token_mirror"})


@dataclass(slots=True)
class _Synced:
    errors: list[str] = field(default_factory=list)


async def _sync(app: Any) -> _Synced:
    """Run the full sync of each mirror whose last call failed."""
    from dfe_engine.api.deps import get_alert_destinations_registry

    # The write turn and the registries read request.app, as an API write does.
    request = Request({"type": "http", "method": "POST", "app": app, "headers": []})
    outcome = _Synced()
    async with background_write_turn(request):
        try:
            await run_blocking(app.state.org_registry.finish_left)
        except Exception as exc:  # kept for the next run
            outcome.errors.append(f"ingest_credentials: {type(exc).__name__}")
        broken = {entry.use for entry in kube_health().broken()}
        if "bearer_token_mirror" in broken:
            try:
                await run_blocking(
                    sync_bearer_tokens,
                    app.state.org_registry,
                    app.state.dfe_secrets,
                    app.state.bearer_mirror,
                )
            except SecretsError as exc:
                outcome.errors.append(f"bearer_token_mirror: {type(exc).__name__}")
        if "alert_destination_mirror" in broken:
            try:
                await run_blocking(get_alert_destinations_registry().sync_mirror)
            except SecretsError as exc:
                outcome.errors.append(f"alert_destination_mirror: {type(exc).__name__}")
    return outcome


def start_mirror_retry(app: Any) -> ReconcileTrigger:
    """Retry *app*'s mirrors from its event loop whenever a call for one fails.

    Call it after the startup syncs, so a mirror they left broken is retried too.

    Returns:
        The trigger, which the app closes before it closes the registries.
    """
    loop = asyncio.get_running_loop()

    def run() -> _Synced:
        return asyncio.run_coroutine_threadsafe(_sync(app), loop).result()

    trigger = ReconcileTrigger(
        run,
        metrics=ReconcileMetrics(app.state.metrics_manager),
        reconcile="secret_mirrors",
        retry_initial_seconds=RETRY_INITIAL_SECONDS,
        retry_max_seconds=RETRY_MAX_SECONDS,
    )

    def retry(use: KubeUse) -> None:
        if use in _MIRRORS:
            trigger.retry()

    app.state.org_registry.on_left = trigger.retry
    if app.state.org_registry.has_left:  # startup's own sync may have been stopped
        trigger.retry()
    kube_health().on_failed(retry)
    for entry in kube_health().broken():
        retry(entry.use)
    return trigger
