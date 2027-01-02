#  Project:      dfe-engine
#  File:         api/pack_apps.py
#  Purpose:      Check the apps a pack needs, and give the overlays that deploy them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The apps a pack needs, as this deployment can run them.

An app that runs once for the stack is deployed by its values overlay, which the pack
writes. An app that runs once a source is deployed by the source, so a need for one is
only checked.
"""

from collections.abc import Sequence
from typing import Any

from fastapi import Request

from dfe_engine.api.deps import request_tenancy
from dfe_engine.appmgmt import catalogue, instances, routing
from dfe_engine.appmgmt.catalogue import Multiplicity
from dfe_engine.appmgmt.scaling import DeployTarget
from dfe_engine.appmgmt.seed_instances import SEED_INSTANCE
from dfe_engine.gitcrud.engine import ResourceNotFoundError, get_path
from dfe_engine.gitcrud.staged import StagedCrud
from dfe_engine.packs.change import PackChangeError
from dfe_engine.packs.manifest import AppNeed
from dfe_engine.packs.record import differing_paths
from dfe_engine.settings import DFESettings
from dfe_engine.source.flow import (
    ARCHIVER_SERVICE,
    FETCHER_SERVICE,
    LOADER_SERVICE,
    RECEIVER_SERVICE,
    FlowError,
    resolve_flow,
)
from dfe_engine.source.models import Source
from dfe_engine.source.registry import (
    SourceNotFoundError,
    SourceRegistry,
    SourceUnreadableError,
)
from dfe_engine.yaml_utils import STORED_YAML_ERRORS


def _unmet(reason: str) -> PackChangeError:
    return PackChangeError("pack_needs_unmet", f"the pack can't be installed: {reason}")


class PackApps:
    """The apps of one change, read through its staged view."""

    name = instances.HELMVARS_CLASS

    def __init__(self, request: Request, settings: DFESettings, view: StagedCrud) -> None:
        self._request = request
        self._settings = settings
        self._view = view
        self._sources = SourceRegistry(crud=view)

    def engine_paths(self, overlay: str) -> tuple[str, ...]:
        """Each block the engine compiles into *overlay* from the sources."""
        app = catalogue.APP_CATALOGUE.get(self.service(overlay))
        if app is None:
            return ()
        paths = dict(app.routing_paths)
        for block in routing.ACKNOWLEDGEMENTS_BLOCKS.keys() & paths.keys():
            # The engine only writes true there, so any other value is an operator's edit.
            if self._stored(overlay, paths[block]) not in (None, True):
                del paths[block]
        routed = paths.get("routing")
        # The engine writes only file_durable there, so any other key is an operator's edit.
        if routed and self._stored(overlay, f"{routed}.dlq") not in (None, {"file_durable": True}):
            del paths["routing"]
        return tuple(sorted(paths.values()))

    def _stored(self, overlay: str, path: str) -> Any:
        """What *overlay* holds at *path*, None where it holds nothing that loads."""
        try:
            doc = self._view.get(instances.HELMVARS_CLASS, overlay)
        except (ResourceNotFoundError, *STORED_YAML_ERRORS):
            return None
        return get_path(doc, path)

    def overlays(self, needs: Sequence[AppNeed]) -> dict[str, dict[str, Any]]:
        """Return the overlay each stack-wide app runs from, by its name.

        Raises:
            PackChangeError: An app isn't in the app manifest, isn't deployed in this
                profile or has no chart pinned, or the need names a source wrongly.
        """
        found: dict[str, dict[str, Any]] = {}
        for need in needs:
            app = catalogue.APP_CATALOGUE.get(need.app)
            if app is None:
                raise _unmet(f"it needs {need.app}, which isn't in this DFE's app manifest")
            profile = self._settings.deployment.profile
            if not app.offered_in(profile):
                raise _unmet(f"it needs {need.app}, which the {profile} profile doesn't deploy")
            if not self._pinned(need.app):
                raise _unmet(f"it needs {need.app}, and this DFE pins no chart digest for it")
            if (app.multiplicity is Multiplicity.SINGLE) == (need.source is not None):
                wanted = "names no source" if need.source else "names the source it runs for"
                raise _unmet(f"a need for {need.app} {wanted}")
            if app.multiplicity is Multiplicity.SINGLE:
                instance = instances.instance_of(need.app, SEED_INSTANCE)
                found[instance.overlay_name] = instances.initial_overlay(instance)
        return found

    @property
    def _pins(self) -> set[str]:
        """The charts this deployment says it pins, none where it says nothing."""
        pinned = self._settings.deployment.pinned_charts
        return {name.strip() for name in pinned.split(",")} - {""}

    @property
    def pins_known(self) -> bool:
        """Whether this deployment says which charts it pins, or runs none."""
        return self._settings.deployment.target != DeployTarget.KUBERNETES or bool(self._pins)

    def _pinned(self, service: str) -> bool:
        kubernetes = self._settings.deployment.target == DeployTarget.KUBERNETES
        return not (kubernetes and self._pins) or service in self._pins

    def service(self, overlay: str) -> str:
        """Return the app *overlay* deploys."""
        app = instances.parse_overlay_name(overlay)
        return app.service if app is not None else ""

    def running(self, overlay: str) -> bool:
        """Whether the app of *overlay* is deployed, under any name."""
        return bool(instances.list_instances(self._view, self.service(overlay)))

    def sources_for(self, service: str) -> set[str]:
        """Return each source left that is to run *service*, on or off, deployed or not.

        One that can't be read may need any app.
        """
        app = catalogue.APP_CATALOGUE.get(service)
        if app is None or not app.has_compiled_routing:
            return set()
        sources = self._sources.get_all_sources()
        unreadable = set(self._sources.stored_names()) - {source.source for source in sources}
        return unreadable | {source.source for source in sources if service in _apps_of(source)}

    def not_running(self, need: AppNeed) -> str | None:
        """Return why the app of a source that needs it doesn't run yet, None where it does.

        Raises:
            PackChangeError: This DFE can't run the source.
        """
        try:
            source = self._sources.get_source(need.source or "")
            resolve_flow(source, self._settings)
            if source.state != "active":
                return f"the source is {source.state}"
            if source.deployed_version is None:
                return "the source isn't deployed"
            routing.compile_for(
                catalogue.descriptor(need.app),
                self._sources,
                self._settings,
                instance=source.source,
                tenancy=request_tenancy(self._request),
            )
        except (SourceNotFoundError, FlowError) as exc:
            raise _unmet(f"it needs {need.app} for {need.source!r}: {exc}") from exc
        except (SourceUnreadableError, routing.RoutingNotApplicableError) as exc:
            return str(exc)
        return None

    def own_files(self, source: str) -> list[str]:
        """Return the name of each overlay and parked file kept for *source* alone."""
        deployed = [(a, a.overlay_name) for a in instances.list_instances(self._view)]
        parked = [(a, a.parked_name) for a in instances.list_parked(self._view)]
        return [
            name
            for app, name in (*deployed, *parked)
            if app.instance == source and app.descriptor.routing_is_per_instance
        ]

    def authored(self, name: str) -> bool:
        """Whether an operator changed the overlay or parked file *name*.

        That is any difference from what the engine writes, and all of a parked file.
        """
        app = instances.parse_overlay_name(name)
        if app is None:
            return True
        try:
            doc = self._view.find(self.name, name) or {}
        except STORED_YAML_ERRORS:
            return True
        made = instances.initial_overlay(app)
        return bool(differing_paths(doc, made, self.engine_paths(name)))


def _apps_of(source: Source) -> set[str]:
    """Return each app *source* runs, as deployed and as edited since."""
    needed = {LOADER_SERVICE}
    for version in source.live_versions():
        if version.fetcher is not None:
            needed.add(FETCHER_SERVICE)
        elif version.external is None:
            needed.add(RECEIVER_SERVICE)
        if version.archive:
            needed.add(ARCHIVER_SERVICE)
        if version.transform is not None:
            needed.add(catalogue.transform_service(version.transform.engine))
    return needed
