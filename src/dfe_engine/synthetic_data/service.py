#  Project:      dfe-engine
#  File:         synthetic_data/service.py
#  Purpose:      Synthetic data orchestration - pack listing, bounded generate, stream tasks
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Synthetic data service - the API-facing orchestration layer.

Resolves schema refs against the schemas root (the dfe-schemas package or
``DFE_ENGINE_SCHEMAS_DIR``), enforces the settings ceilings (count, rate, stream
duration), and runs stream deliveries as TaskManager coroutines with
progress reporting. Refs are containment-checked against the schemas root,
so a traversal ref can never read outside it.
"""

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from scalo.grippo import mask_url_userinfo
from scalo.logger import logger
from scalo.outbound import BlockedUrlError, confine_outbound_url

from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.schema.schema_loader import (
    SchemaLoader,
    SchemaLoadError,
    _resolve_schemas_root,
    resolve_schema_yaml_path,
)
from dfe_engine.synthetic_data.models import (
    GenerateRequest,
    GenerateResult,
    LookalikeRequest,
    PackInfo,
    StreamRequest,
    StreamSummary,
    SyntheticDataError,
)
from dfe_engine.synthetic_data.sample_source import SampleEventFactory
from dfe_engine.synthetic_data.schema_source import SchemaEventFactory, _provider_from_path
from dfe_engine.synthetic_data.stream import HttpPostSink, stream_events

if TYPE_CHECKING:
    from dfe_engine.settings import DFESettings, SyntheticDataSettings
    from dfe_engine.synthetic_data.credential import StreamCredential


RECEIVER_APP = "dfe-receiver"


def own_receiver_hosts(settings: DFESettings) -> frozenset[str]:
    """Every hostname this deployment's own receiver answers on.

    The receiver's Service name comes from the app manifest, qualified by the
    engine's namespace, plus its listener alias when the pools sit behind a mesh.
    An unreadable manifest gives none, so streams fall back to the configured hosts.
    """
    from dfe_engine.appmgmt import catalogue

    try:
        app = catalogue.load_catalogue()[RECEIVER_APP]
    except catalogue.CatalogueError, KeyError:
        return frozenset()
    name = catalogue.deployed_name(app, "")
    hosts = {name}
    namespace = settings.deployment.namespace
    if namespace:
        hosts |= {
            f"{name}.{namespace}",
            f"{name}.{namespace}.svc",
            f"{name}.{namespace}.svc.cluster.local",
        }
    transport = settings.transport
    if transport.mesh_enabled and transport.mesh_namespace and catalogue.MESH_HOST_PATTERN:
        hosts.add(
            catalogue.MESH_HOST_PATTERN.format(
                **{
                    catalogue.MESH_INSTANCE: name,
                    catalogue.MESH_NAMESPACE: transport.mesh_namespace,
                }
            )
        )
    return frozenset(host.lower() for host in hosts)


class SyntheticDataService:
    """Pack discovery + bounded generation against the configured ceilings."""

    def __init__(
        self,
        settings: SyntheticDataSettings,
        own_receivers: frozenset[str] = frozenset(),
        tls: OutboundTls = OutboundTls(),
    ) -> None:
        self.settings = settings
        self._own_receivers = own_receivers
        self._tls = tls

    # -- schema resolution -----------------------------------------

    def _schemas_root(self) -> Path:
        root = _resolve_schemas_root()
        if root is None:
            raise SyntheticDataError(
                "No schemas root available (dfe-schemas package or DFE_ENGINE_SCHEMAS_DIR)"
            )
        return root

    def resolve_ref(self, ref: str) -> Path:
        """Resolve a schema ref to a YAML path inside the schemas root."""
        root = self._schemas_root()
        path = resolve_schema_yaml_path(root, ref)
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise SyntheticDataError(f"Schema ref {ref!r} escapes the schemas root")
        if not resolved.exists():
            raise SyntheticDataError(f"Schema ref {ref!r} not found under {root}")
        return resolved

    def list_packs(self) -> list[PackInfo]:
        """List meta schemas the generator can drive (scenario/hint counts included)."""
        root = self._schemas_root()
        packs: list[PackInfo] = []
        for path in sorted((root / "meta").rglob("*.yaml")):
            ref = path.relative_to(root).with_suffix("").as_posix()
            try:
                entry = SchemaLoader.load_version_entry(path)
            except SchemaLoadError as exc:
                logger.warning(f"synthetic-data: skipping unreadable schema {ref}: {exc}")
                continue
            columns = [c for c in entry.get("columns", []) if isinstance(c, dict)]
            source_cols = [c for c in columns if str(c.get("expr", "")).startswith("@source")]
            scenarios = (entry.get("synthetic") or {}).get("scenarios") or []
            packs.append(
                PackInfo(
                    ref=ref,
                    provider=_provider_from_path(path),
                    columns=len(source_cols),
                    scenarios=len(scenarios),
                    hinted_columns=sum(1 for c in columns if c.get("synthetic")),
                )
            )
        return packs

    def build_factory(
        self,
        ref: str,
        *,
        version: str | None = None,
        seed: int | None = None,
        tags: dict[str, Any] | None = None,
        mark_synthetic: bool = True,
    ) -> SchemaEventFactory:
        """Build an event factory for a resolved schema ref."""
        path = self.resolve_ref(ref)
        return SchemaEventFactory.from_schema(
            path, version=version, seed=seed, tags=tags, mark_synthetic=mark_synthetic
        )

    # -- operations ------------------------------------------------

    def generate(self, req: GenerateRequest) -> GenerateResult:
        """Generate a bounded batch inline."""
        if req.count > self.settings.max_count:
            raise SyntheticDataError(
                f"count {req.count} exceeds the configured ceiling {self.settings.max_count}"
            )
        factory = self.build_factory(
            req.schema_ref,
            version=req.version,
            seed=req.seed,
            tags=req.tags,
            mark_synthetic=req.mark_synthetic,
        )
        rate = min(req.rate_eps or self.settings.default_rate_eps, self.settings.max_rate_eps)
        events = factory.events(req.count, end=datetime.now(UTC), rate_eps=rate)
        return GenerateResult(
            schema_ref=req.schema_ref,
            version=req.version,
            count=len(events),
            seed=req.seed,
            events=events,
        )

    def generate_lookalike(self, req: LookalikeRequest) -> GenerateResult:
        """Generate a bounded lookalike batch from a supplied sample."""
        if req.count > self.settings.max_count:
            raise SyntheticDataError(
                f"count {req.count} exceeds the configured ceiling {self.settings.max_count}"
            )
        if not (req.rows or req.lines):
            raise SyntheticDataError("lookalike needs sample input: rows and/or lines")
        factory = SampleEventFactory(
            rows=req.rows,
            lines=req.lines,
            seed=req.seed,
            tags=req.tags,
            mark_synthetic=req.mark_synthetic,
        )
        rate = min(req.rate_eps or self.settings.default_rate_eps, self.settings.max_rate_eps)
        events = factory.events(req.count, end=datetime.now(UTC), rate_eps=rate)
        return GenerateResult(schema_ref="sample", count=len(events), seed=req.seed, events=events)

    def validate_stream(self, req: StreamRequest) -> None:
        """Fail fast on a bad stream request (before it becomes a task).

        A receiver host the caller chose is resolved, so call this off the event loop.

        Raises:
            SyntheticDataError: An unbounded stream, a ceiling exceeded, a receiver
                URL that is malformed, outside the allowlist or on a blocked address,
                or an unknown schema.
        """
        if req.count is None and req.duration_s is None:
            raise SyntheticDataError("stream needs a bound: count and/or duration_s")
        if req.count is not None and req.count > self.settings.max_count:
            raise SyntheticDataError(
                f"count {req.count} exceeds the configured ceiling {self.settings.max_count}"
            )
        if req.duration_s is not None and req.duration_s > self.settings.max_stream_seconds:
            raise SyntheticDataError(
                f"duration_s {req.duration_s} exceeds the configured ceiling "
                f"{self.settings.max_stream_seconds}"
            )
        if not req.receiver_url.startswith(("http://", "https://")):
            raise SyntheticDataError("receiver_url must be http(s)")
        host = _receiver_host(req.receiver_url)
        allowed = self._allowed_hosts()
        if allowed and host not in allowed:
            raise SyntheticDataError(
                f"receiver host {host!r} is not in synthetic_data.allowed_receiver_hosts"
            )
        # The operator may point its own receiver at loopback in a local stack, so
        # only a host the caller chose is confined.
        if host not in self._own_hosts():
            try:
                confine_outbound_url(req.receiver_url, "receiver_url")
            except BlockedUrlError as exc:
                raise SyntheticDataError(str(exc)) from exc
        self.resolve_ref(req.schema_ref)

    def _allowed_hosts(self) -> set[str]:
        """``allowed_receiver_hosts`` as lower-case hostnames, empty when unset."""
        listed = self.settings.allowed_receiver_hosts.split(",")
        return {host.strip().lower() for host in listed if host.strip()}

    def _own_hosts(self) -> set[str]:
        """Hosts the operator configured as this deployment's receiver."""
        own = self._allowed_hosts() | self._own_receivers
        autostart = urlsplit(self.settings.autostart_receiver_url).hostname
        if autostart:
            own.add(autostart)
        return own

    def presents_credential(self, receiver_url: str) -> bool:
        """Whether a stream to *receiver_url* may carry the engine's ingest token.

        Only to the deployment's own receiver, over http or https: a name it answers on
        (:func:`own_receiver_hosts`), the host of ``autostart_receiver_url`` or one of
        ``allowed_receiver_hosts``. Any other host is the caller's choice, so its
        stream goes without the token.
        """
        target = urlsplit(receiver_url)
        if (target.scheme not in ("http", "https")) or (not target.hostname):
            return False
        return target.hostname in self._own_hosts()

    def stream_auth(
        self, req: StreamRequest, credential: StreamCredential | None
    ) -> tuple[dict[str, str], float]:
        """The headers a stream posts with, and until when it retries a 401.

        *credential*'s token goes only where :meth:`presents_credential` allows and
        the request carries no ``Authorization`` of its own.
        """
        headers = dict(req.headers or {})
        if (credential is None) or (caller_authorises(headers)):
            return headers, 0.0
        if not (self.presents_credential(req.receiver_url)):
            logger.warning(
                "synthetic stream sent without the engine credential: the receiver is "
                "not the deployment's own",
                receiver_url=req.receiver_url,
            )
            return headers, 0.0
        headers["Authorization"] = f"Bearer {credential.token}"
        return headers, credential.refused_until

    async def run_stream(
        self,
        req: StreamRequest,
        *,
        credential: StreamCredential | None = None,
        task: Any = None,
    ) -> dict[str, Any]:
        """Stream to the receiver as a TaskManager coroutine, authorised as :meth:`stream_auth` says. Returns the summary."""
        factory = self.build_factory(
            req.schema_ref,
            version=req.version,
            seed=req.seed,
            tags=req.tags,
            mark_synthetic=req.mark_synthetic,
        )
        headers, refused_until = self.stream_auth(req, credential)
        sink = HttpPostSink(
            req.receiver_url,
            batch_max=req.batch_max,
            headers=headers,
            ndjson=req.ndjson,
            refused_until=refused_until,
            tls=self._tls,
        )
        rate = min(req.rate_eps or self.settings.default_rate_eps, self.settings.max_rate_eps)
        started = time.monotonic()

        emitted = await stream_events(
            factory,
            _ProgressSink(sink, task, started, req),
            rate_eps=rate,
            count=req.count,
            duration_s=req.duration_s,
        )
        return StreamSummary(
            schema_ref=req.schema_ref,
            receiver_url=mask_url_userinfo(req.receiver_url),
            emitted=emitted,
            sent=sink.sent,
            failed=sink.failed,
            seconds=round(time.monotonic() - started, 1),
        ).model_dump(by_alias=True)


def _receiver_host(url: str) -> str:
    """Return the host of ``url``, empty when it names none.

    Raises:
        SyntheticDataError: ``url`` is malformed. The message quotes none of it.
    """
    try:
        parsed = urlsplit(url)
        # Reading the port is what checks it.
        _ = parsed.port
    except ValueError:
        parsed = None
    if parsed is None or any(char.isspace() for char in url):
        raise SyntheticDataError("receiver_url is not a URL")
    return parsed.hostname or ""


def caller_authorises(headers: dict[str, str] | None) -> bool:
    """Whether *headers* carry the caller's own receiver auth, which the engine's token then stays out of."""
    return any(name.lower() == "authorization" for name in headers or {})


class _ProgressSink:
    """Wraps the delivery sink to report task progress every 25 events."""

    def __init__(self, base: HttpPostSink, task: Any, started: float, req: StreamRequest) -> None:
        self._base = base
        self._task = task
        self._started = started
        self._req = req
        self._emitted = 0

    async def __call__(self, event: dict[str, Any]) -> None:
        await self._base(event)
        self._emitted += 1
        if self._task is not None and self._emitted % 25 == 0:
            self._task.set_progress(
                _progress(self._emitted, self._started, self._req),
                f"{self._emitted} events ({self._base.failed} failed)",
            )

    async def flush(self) -> None:
        await self._base.flush()

    async def aclose(self) -> None:
        await self._base.aclose()


def _progress(emitted: int, started: float, req: StreamRequest) -> int:
    if req.count:
        return min(99, int(emitted * 100 / req.count))
    if req.duration_s:
        return min(99, int((time.monotonic() - started) * 100 / req.duration_s))
    return 0
