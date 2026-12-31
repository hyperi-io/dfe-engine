#  Project:      dfe-engine
#  File:         gitcrud/registry.py
#  Purpose:      Registry of Governed Ops resource classes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Registry mapping a class name to its ResourceClass descriptor.

The default registry seeds the DFE Governed Ops resource classes. Directories are the
deploy-repo layout from docs/architecture.md. They are config, not hardcoded
behaviour, so a deployment can override them.
"""

from collections.abc import Iterable, Mapping
from functools import partial
from typing import Any

from .models import MAX_TUNING_BYTES, Layout, ResourceClass


def _check_app_overlay(name: str, doc: dict) -> None:
    """Refuse a deployed instance overlay holding a null its app's parser refuses.

    Judged by the ApplicationSet's own selection, so a hand-named overlay is judged
    too, while a parked copy, which it does not select, is not. The app is the one
    the overlay's ``deploy.service`` names.
    """
    # At call time: appmgmt reads the deploy repo through this package.
    from dfe_engine.appmgmt.contract import check_overlay
    from dfe_engine.appmgmt.instances import is_deployed_overlay

    if is_deployed_overlay(name):
        check_overlay(doc)


def _check_against_deployment(repo: Any, name: str, doc: dict) -> None:
    """Refuse an instance overlay a shared container cannot take beside the others.

    At the write itself, so every writer of the class meets it: the API, an action,
    the generic key routes, the seeds and the local CLI.
    """
    # At call time: appmgmt reads the deploy repo through this package.
    from dfe_engine.appmgmt.appconfig import require_shared_fit

    require_shared_fit(repo, name, doc)


def _check_relay_delivery(
    repo: Any, artifacts: Mapping[str, str | bytes], deletions: list[str]
) -> None:
    """Refuse a change that adds an unsafe delivery setting or a bindings override."""
    # At call time: appmgmt reads the deploy repo through this package.
    from dfe_engine.appmgmt.relay_delivery import require_derived_bindings, require_safe_change
    from dfe_engine.yaml_utils import yaml_parse_scope

    with yaml_parse_scope():
        require_derived_bindings(repo, artifacts)
        require_safe_change(repo, artifacts, deletions)


def _check_feed_document(cls: str, name: str, doc: dict) -> None:
    """Refuse a feed, group, tuning, choice or catalogue item its own route would refuse.

    An action and the generic key routes write these files too, and a pass that meets one
    it can't read holds back every rule that rests on it.
    """
    # At call time: the feeds package reads the deploy repo through this one.
    from pydantic import ValidationError

    from dfe_engine.appmgmt.contract import RefusedConfigError
    from dfe_engine.feeds.models import (
        FETCH_RECORD,
        CatalogueItem,
        Feed,
        RuleChoice,
        RuleGroup,
        RuleTuning,
    )

    if cls == "catalogue" and name.rpartition("/")[2] == FETCH_RECORD:
        return
    models = {
        "feeds": Feed,
        "rule_groups": RuleGroup,
        "rule_tunings": RuleTuning,
        "rule_choices": RuleChoice,
        "catalogue": CatalogueItem,
    }
    try:
        held = models[cls].model_validate(doc)
    except ValidationError as exc:
        # The message alone: a location's value can hold a password.
        raise RefusedConfigError(
            {
                (path := ".".join(str(part) for part in error["loc"]) or name): (
                    f"{path}: {error['msg']}"
                )
                for error in exc.errors(include_input=False, include_url=False)
            }
        ) from None
    if isinstance(held, RuleChoice) and held.empty:
        raise RefusedConfigError({name: f"{name} chooses nothing, so delete it"})


def _check_source_write(engine: Any, name: str, doc: dict) -> None:
    """Refuse a source edit that would stop a site writing it."""
    # At call time: the source registry reads this package.
    from dfe_engine.source.registry import check_bound_source

    check_bound_source(engine, name, doc)


def _check_source_delete(engine: Any, name: str) -> None:
    """Refuse deleting a source a site writes."""
    from dfe_engine.source.registry import check_bound_source

    check_bound_source(engine, name, None)


def _hold_credential_writes() -> Any:
    """The lock that keeps a credential write out from a source check to its commit."""
    from dfe_engine.source.registry import holding_tenancy

    return holding_tenancy()


class UnknownResourceClassError(KeyError):
    """Raised when a resource-class name is not registered."""


class ResourceClassRegistry:
    """Holds the known resource types. Resolves one by name.

    Each registered ResourceClass is a resource TYPE (one directory). Several types
    share an RBAC `rbac_prefix` (the high-level CLASS). RBAC is bound at the class
    level (the prefix), so a `governance:write` grant covers every governance type
    (accounts/groups/roles/actions/policies) - never per-file.
    """

    def __init__(self, classes: Iterable[ResourceClass]) -> None:
        self._by_name: dict[str, ResourceClass] = {c.name: c for c in classes}

    def get(self, name: str) -> ResourceClass:
        """The named resource class, raising UnknownResourceClassError."""
        try:
            return self._by_name[name]
        except KeyError:
            raise UnknownResourceClassError(name) from None

    def names(self) -> list[str]:
        """All resource-type names."""
        return sorted(self._by_name)

    def all(self) -> list[ResourceClass]:
        """Every registered resource class."""
        return [self._by_name[n] for n in self.names()]

    def classes(self) -> list[str]:
        """Distinct RBAC class prefixes (the high-level RBAC handles)."""
        return sorted({c.rbac_prefix or c.name for c in self._by_name.values()})


def default_registry() -> ResourceClassRegistry:
    """DFE Governed Ops resource types for the DEPLOY repo (see docs/architecture.md).

    Typed entries sharing RBAC class prefixes. Scope here is the deploy repo:
    `helmvars` (overlays), the `governance` class (rbac + actions + policies),
    `library` (versioned artefacts an instance links its consumed files to),
    `sources` (the all-in-one source-definition doc under config/sources - the
    first datamodel class to land in the deploy repo), `derived_schemas` (the
    column selections those sources name), and `hunts` + `rules` (what the hunt
    runner executes), and `meta_schemas` (the meta schemas an operator writes, which
    the shipped dfe-schemas tree does not carry). Fieldmaps stay in the dfe-schemas
    tree. Hunt alert-destinations arrive with the multi-repo work (option A).
    """
    return ResourceClassRegistry(
        [
            # helmvars class - deployment overlays
            ResourceClass(
                "helmvars",
                "values",
                rbac_prefix="helmvars",
                check=_check_app_overlay,
                repo_check=_check_against_deployment,
                publish_check=_check_relay_delivery,
            ),
            # The same class for the charts that are NOT app instances - the
            # backing-service and platform overlays. A separate DIRECTORY because
            # anything under values/ becomes an Argo application: the appset's
            # `values/*-values.yaml` glob reaches git as a pathspec, where `*`
            # matches `/`, so a subdirectory does not hide a file from it.
            ResourceClass("infravars", "infra", rbac_prefix="helmvars"),
            # datamodel class - source definitions. The stored doc IS the
            # exchange format (API payload = file = gitcrud doc). The Source
            # model owns its own semver version envelope (current/versions/
            # deployed_version), which is what versioned=True declares here.
            ResourceClass(
                "sources",
                "config/sources",
                rbac_prefix="source",
                versioned=True,
                repo_check=_check_source_write,
                delete_check=_check_source_delete,
                hold=_hold_credential_writes,
            ),
            # datamodel class - compatibility profiles, the rule rows a source binds to
            # read another platform's header. Core ones are seeded from dfe-schemas.
            ResourceClass(
                "compat_profiles",
                "config/compat-profiles",
                rbac_prefix="source",
                versioned=True,
            ),
            # datamodel class - a deployment's own column selections over a meta
            # schema, versioned and audited beside the sources that name them.
            # nested: the registry key carries a group (beats/filebeat_auth).
            # versioned: the doc owns a semver envelope, as the Source model does.
            ResourceClass(
                "derived_schemas",
                "config/schemas/derived",
                rbac_prefix="schema",
                versioned=True,
                nested=True,
            ),
            # datamodel class - the meta schemas an operator writes, keyed by the full
            # registry key (meta/beats/filebeat). The shipped ones stay in the schemas tree.
            ResourceClass(
                "meta_schemas",
                "config/schemas/definitions",
                rbac_prefix="schema",
                versioned=True,
                nested=True,
            ),
            # hunt classes - the hunt definitions and the detection rules they
            # name. The hunt runner reads both directories off a git-sync of
            # this repo (dfe-infra#212), so they are unversioned and the stored
            # doc is exactly what the runner parses. rbac_prefix reuses the
            # engine's existing hunt:/rule: grants rather than minting new ones.
            ResourceClass("hunts", "config/hunts", rbac_prefix="hunt"),
            ResourceClass("rules", "config/rules", rbac_prefix="rule"),
            # library class - the versioned artefact library an app instance links
            # its consumed files to. Versioned because a linked artefact is only
            # useful if an earlier version can be pointed at again, and a BUNDLE
            # because it stores authored content: every version is a real file
            # with a real extension, so a reviewer diffs the language itself.
            ResourceClass(
                "library",
                "config/library",
                rbac_prefix="library",
                versioned=True,
                layout=Layout.BUNDLE,
            ),
            # packs class - one install record a pack: what it wrote, and for which orgs.
            ResourceClass("packs", "packs", rbac_prefix="packs"),
            # rule feeds: where rules come from, which run for which orgs, what a
            # person leaves out of them, where one overrules the engine, and each item as fetched (<feed>/<id>).
            ResourceClass(
                "feeds",
                "config/feeds",
                rbac_prefix="feeds",
                check=partial(_check_feed_document, "feeds"),
            ),
            *(
                ResourceClass(
                    name,
                    f"config/{name}",
                    rbac_prefix="rule_groups",
                    nested=name in ("rule_choices", "catalogue"),
                    max_bytes=MAX_TUNING_BYTES if name == "rule_tunings" else None,
                    check=partial(_check_feed_document, name),
                )
                for name in ("rule_groups", "rule_tunings", "rule_choices", "catalogue")
            ),
            # governance class - RBAC + curated actions + protected-var policies
            ResourceClass("accounts", "governance/rbac/accounts", rbac_prefix="governance"),
            ResourceClass("groups", "governance/rbac/groups", rbac_prefix="governance"),
            ResourceClass("roles", "governance/rbac/roles", rbac_prefix="governance"),
            ResourceClass("actions", "governance/actions", rbac_prefix="governance"),
            ResourceClass("policies", "governance/policies", rbac_prefix="governance"),
            # CH RBAC - quota tiers + fixed service roles, reconciled to real CH
            # objects (settings profile + quota + role). Versioned like schemas.
            ResourceClass(
                "ch_tiers", "governance/ch/tiers", rbac_prefix="governance", versioned=True
            ),
            ResourceClass(
                "ch_service_roles",
                "governance/ch/service-roles",
                rbac_prefix="governance",
                versioned=True,
            ),
            # engine-wide gitops settings (the auto-merge flag lives here)
            ResourceClass("gov_settings", "governance/settings", rbac_prefix="governance"),
        ]
    )
