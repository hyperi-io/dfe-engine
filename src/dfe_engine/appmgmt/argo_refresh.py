#  Project:      dfe-engine
#  File:         appmgmt/argo_refresh.py
#  Purpose:      Ask Argo CD to hard-refresh the Applications a deploy-repo push changed
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Hard-refresh the Argo CD Applications a push changed, and read their state.

A refresh Argo starts from a webhook can be folded into a compare that is already
running, and that compare read the repository before the push. The Application then
reports Synced against the old revision until the next push. Annotating the
Application ``argocd.argoproj.io/refresh=hard`` after the push starts a compare that
re-reads the revision.

Argo removes the annotation when the compare it started ends, along with any request
made during that compare. So an Application that still has the annotation is asked only
once Argo has removed it.

The engine talks to the Kubernetes API with its pod's service account, which the
chart's Role limits to get, list and patch on Applications in Argo's namespace. It
finds an Application by the overlay file it reads, because the ApplicationSet that
names it adds the cluster, which the engine is not told.
Everything here is best effort: the push has already landed, so a refused or
unreachable API is logged and the sync result is unchanged. ``read_application``
uses the same client for the GET behind an instance's status.
"""

import os
import ssl
import threading
import time
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

import httpx2
from scalo.logger import logger

from dfe_engine.kube_health import kube_health
from dfe_engine.outbound_tls import OutboundTls

ARGO_NAMESPACE = "argocd"
LOCAL_CLUSTER = "https://kubernetes.default.svc"
REFRESH_ANNOTATION = "argocd.argoproj.io/refresh"
MERGE_PATCH = "application/merge-patch+json"

SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_TIMEOUT_SECONDS = 5.0
_POLL_SECONDS = 1.0
_WAIT_SECONDS = 300.0
"""How long a running compare is waited for, which is Argo CD's own poll interval in dfe-infra."""

_UNREADABLE = (httpx2.HTTPError, AttributeError, KeyError, TypeError, ValueError)
"""What a refused, unreachable or malformed Applications read raises."""


def applications_url(host: str, port: str) -> str:
    """The Kubernetes API path of the Applications in Argo's namespace."""
    # An IPv6 address takes brackets in a URL, or its last group reads as the port.
    netloc = f"[{host}]" if ":" in host else host
    return f"https://{netloc}:{port}/apis/argoproj.io/v1alpha1/namespaces/{ARGO_NAMESPACE}/applications"


def _overlays(application: dict[str, Any]) -> set[str]:
    """The names of the values files an Application reads, without ``.yaml``."""
    spec = application["spec"]
    return {
        PurePosixPath(path).stem
        for source in spec.get("sources") or [spec.get("source") or {}]
        for path in (source.get("helm") or {}).get("valueFiles") or []
    }


def _read_applications(client: httpx2.Client, url: str) -> dict[str, list[dict[str, Any]]]:
    """Return each overlay with the Applications that read it.

    One deploy repository can feed several clusters, so one overlay can have several.
    """
    response = client.get(url)
    response.raise_for_status()
    readers: dict[str, list[dict[str, Any]]] = {}
    for application in response.json()["items"]:
        for overlay in _overlays(application):
            readers.setdefault(overlay, []).append(application)
    return readers


def _own_cluster_first(application: dict[str, Any]) -> tuple[bool, str]:
    """Order Applications with the engine's own cluster first, then by name.

    The engine reads Argo CD through its own cluster's API, so the cluster Argo CD
    calls local is the engine's.
    """
    server = (application["spec"].get("destination") or {}).get("server")
    return server != LOCAL_CLUSTER, application["metadata"]["name"]


def _api_port() -> str:
    """The port the Kubernetes API listens on, as the pod was started against it."""
    return os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS") or os.environ.get(
        "KUBERNETES_SERVICE_PORT", "443"
    )


def _api_client(
    host: str,
    *,
    transport: httpx2.BaseTransport | None,
    service_account: Path,
    tls: OutboundTls,
    content_type: str | None = None,
) -> httpx2.Client | None:
    """Return a client that carries the pod's token, or None when there is no cluster to call.

    Off a cluster there is no host to dial, and with no service account mounted there
    is no token to send.
    """
    if not host and transport is None:
        return None
    try:
        token = (service_account / "token").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    ca = service_account / "ca.crt"
    headers = {"Authorization": f"Bearer {token}"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    try:
        verify = tls.context(cafile=str(ca) if ca.is_file() else None, connection=host or None)
    except (OSError, ssl.SSLError) as exc:
        kube_health().failed("argo_applications", exc)
        _warn_once("ca", "argo client unavailable: the service account CA is unreadable", str(exc))
        return None
    return httpx2.Client(
        transport=transport,
        verify=verify,
        timeout=_TIMEOUT_SECONDS,
        headers=headers,
    )


def _ask(client: httpx2.Client, url: str, application: dict[str, Any]) -> bool:
    """Ask for a hard refresh, or return False while Argo CD is still doing an earlier one."""
    one = f"{url}/{application['metadata']['name']}"
    current = client.get(one).raise_for_status().json()
    if REFRESH_ANNOTATION in (current["metadata"].get("annotations") or {}):
        return False
    body = {"metadata": {"annotations": {REFRESH_ANNOTATION: "hard"}}}
    client.patch(one, json=body).raise_for_status()
    return True


def refresh_in_background(overlays: Iterable[str], *, tls: OutboundTls) -> None:
    """Refresh on a thread, because a compare it waits for can take longer than a request."""
    threading.Thread(
        target=_refresh_and_report, args=(list(overlays), tls), name="argo-refresh", daemon=True
    ).start()


def _refresh_and_report(overlays: list[str], tls: OutboundTls) -> None:
    failed = refresh_applications(overlays, tls=tls)
    if failed:
        logger.warning("Argo CD not asked to refresh", overlays=failed)


def refresh_applications(
    overlays: Iterable[str],
    *,
    wait_seconds: float = _WAIT_SECONDS,
    transport: httpx2.BaseTransport | None = None,
    service_account: Path = SERVICE_ACCOUNT,
    tls: OutboundTls = OutboundTls(),
) -> list[str]:
    """Annotate every Application that reads an overlay, and return the overlays that failed.

    Never raises. Off a cluster, with no service account mounted, nothing is sent and
    every overlay is returned as not refreshed. An overlay no Application reads yet is
    logged and not returned: Argo CD reads the push when it creates the Application.

    Args:
        overlays: Overlay names, the deploy repository's file names without ``.yaml``.
        wait_seconds: How long to wait for a refresh Argo CD is already doing.
        transport: An httpx2 transport in place of the cluster connection, for tests.
        service_account: The mounted service account directory.
        tls: TLS posture of the connection to the Kubernetes API.
    """
    wanted = list(dict.fromkeys(overlays))
    if not wanted:
        return []
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    url = applications_url(host, _api_port())
    client = _api_client(
        host,
        transport=transport,
        service_account=service_account,
        tls=tls,
        content_type=MERGE_PATCH,
    )
    if client is None:
        logger.warning("argo refresh skipped: no cluster API or service account token")
        return wanted
    failed: list[str] = []
    with client:
        try:
            readers = _read_applications(client, url)
        except _UNREADABLE as exc:
            kube_health().failed("argo_applications", exc)
            logger.warning("argo applications unreadable, none refreshed", error=str(exc))
            return wanted
        kube_health().worked("argo_applications")
        unasked: list[tuple[str, dict[str, Any]]] = []
        for overlay in wanted:
            applications = readers.get(overlay, [])
            if not applications:
                logger.info("no Argo CD Application reads the overlay yet", overlay=overlay)
            unasked += [(overlay, application) for application in applications]
        give_up = time.monotonic() + wait_seconds
        while True:
            busy = []
            for overlay, application in unasked:
                try:
                    if not _ask(client, url, application):
                        busy.append((overlay, application))
                except _UNREADABLE as exc:
                    kube_health().failed("argo_applications", exc)
                    logger.warning("argo hard refresh failed", overlay=overlay, error=str(exc))
                    failed.append(overlay)
            unasked = busy
            if not unasked or time.monotonic() >= give_up:
                break
            time.sleep(_POLL_SECONDS)
    failed += [overlay for overlay, _ in unasked]
    return list(dict.fromkeys(failed))


def read_application(
    overlay: str,
    *,
    transport: httpx2.BaseTransport | None = None,
    service_account: Path = SERVICE_ACCOUNT,
    tls: OutboundTls = OutboundTls(),
) -> dict[str, Any] | None:
    """Return the Argo Application that reads *overlay* as the API serves it, or None.

    Off a cluster, or with no service account mounted, nothing is sent and None comes
    back without a log line, because a status call asks on every poll. A refused,
    missing or slow API logs one warning and also returns None. Where several
    clusters read the overlay, the engine's own is returned. The list is read once per
    overlay and its Application by name after that, while that one still reads it.

    Args:
        overlay: Overlay name, the deploy repository's file name without ``.yaml``.
        transport: An httpx2 transport in place of the cluster connection, for tests.
        service_account: The mounted service account directory.
        tls: TLS posture of the connection to the Kubernetes API.

    Returns:
        The Application object, its ``status`` as Argo CD wrote it.
    """
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    client = _api_client(
        host,
        transport=transport,
        service_account=service_account,
        tls=tls,
    )
    if client is None:
        return None
    url = applications_url(host, _api_port())
    with client:
        try:
            if name := _names.get(overlay):
                response = client.get(f"{url}/{name}")
                if response.status_code != httpx2.codes.NOT_FOUND:
                    response.raise_for_status()
                    known: dict[str, Any] = response.json()
                    if overlay in _overlays(known):
                        kube_health().worked("argo_applications")
                        _warned.pop(overlay, None)
                        return known
                _names.pop(overlay, None)
            applications = _read_applications(client, url).get(overlay, [])
            kube_health().worked("argo_applications")
            found = min(applications, key=_own_cluster_first, default=None)
            if found is None:
                _warn_once(overlay, "no Argo CD Application reads the overlay", "missing")
                return None
            _names[overlay] = found["metadata"]["name"]
        except _UNREADABLE as exc:
            kube_health().failed("argo_applications", exc)
            _warn_once(overlay, "argo application read failed", type(exc).__name__, str(exc))
            return None
    _warned.pop(overlay, None)
    return found


_names: dict[str, str] = {}
"""The Application last found reading each overlay, so a status poll does not list them all."""

_warned: dict[str, str] = {}
"""The last failure logged per key: a status poll repeats a failed read every few seconds."""


def _warn_once(key: str, message: str, kind: str, detail: str = "") -> None:
    """Log ``message`` for ``key`` only when its failure ``kind`` differs from the last logged."""
    if _warned.get(key) == kind:
        return
    _warned[key] = kind
    logger.warning(message, target=key, error=detail or kind)
