"""Shared FastAPI dependencies for DFE Engine API.

Registry singletons are initialized in the lifespan handler and resolved
per-request via ``Depends()``.  Authentication checks four paths in order:

1. OIDC headers (X-Oidc-Subject) -- Envoy Gateway fronted. Trusted ONLY
   when auth.trust_proxy_auth_headers is set (else ignored, fail closed)
2. API key (X-API-Key) -- machine-to-machine
3. JWT Bearer -- standalone/Docker users
4. Auth disabled -- dev/test default, root context
"""

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

from fastapi import Depends, Header, Request, status
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts
from scalo.api import ProblemError, permission
from scalo.concurrency import run_blocking
from scalo.logger import logger
from scalo.secrets import SecretsError
from starlette.routing import BaseRoute

from dfe_engine.api.errors import backend_failure
from dfe_engine.api.metrics import ApiMetrics
from dfe_engine.api.password_change import refuse_until_password_changed
from dfe_engine.api.recovery_session import refuse_outside_recovery
from dfe_engine.appmgmt.appconfig import SharedInstanceConflictError, shown_refusal
from dfe_engine.appmgmt.catalogue import DEPLOY_SERVICE_PATH
from dfe_engine.appmgmt.instances import HELMVARS_CLASS
from dfe_engine.appmgmt.relay_delivery import RelayDeliveryError
from dfe_engine.auth import (
    AuthContext,
    AuthorizationError,
    Scope,
    ScopedGrant,
    authorize,
    recovery_tokens,
)
from dfe_engine.auth.api_keys import KEY_PREFIX, APIKeyStore
from dfe_engine.auth.audit import (
    audit_jit_failed,
    audit_login_denied,
    audit_permission_denied,
)
from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS_USERNAME
from dfe_engine.auth.groups import Group, GroupStore
from dfe_engine.auth.identity_links import linked_person, linked_through
from dfe_engine.auth.jit import (
    API_KEY_SUBJECT_PREFIX,
    JitAccountUnavailableError,
    JitIdentityCollisionError,
    JitNoRoleError,
    JitSubjectUnusableError,
)
from dfe_engine.auth.membership import groups_held_by
from dfe_engine.auth.models import ORG_ADMIN_ROLE, held_grants, is_platform_role, platform_caller
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.auth.reauth import REAUTH_HEADER, ReauthKind, grant_allows, grant_target
from dfe_engine.auth.recovery_tokens import SUBJECT_PREFIX as RECOVERY_SUBJECT_PREFIX
from dfe_engine.auth.roles import RoleConfig
from dfe_engine.auth.sessions import SESSION_CLAIM, session_ended
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.gitcrud import ResourceNotFoundError
from dfe_engine.gitcrud.engine import get_path, set_path
from dfe_engine.gitcrud.retention import effective_settings
from dfe_engine.http_errors import describe_http_error, failure_reference
from dfe_engine.orgs.registry import UnreadableOrgError
from dfe_engine.orgs.role_groups import org_role_groups_held
from dfe_engine.orgs.tenancy import Tenancy, without_relays, writes_signed_sites
from dfe_engine.orgs.tenant_scope import org_tenant_ids, resolve_orgs
from dfe_engine.secrets import DfeSecrets, build_secret_mirror, build_secrets
from dfe_engine.settings import DFESettings, is_dev_posture
from dfe_engine.source.flow import FETCHER_SERVICE
from dfe_engine.source.site_writes import SourceBoundError

if TYPE_CHECKING:
    from dfe_engine.auth.jwt_authority import JwtAuthority

# -- Settings --------------------------------------------------


def get_app_settings(request: Request) -> DFESettings:
    """Get settings from app state (set in create_app)."""
    return request.app.state.settings


Settings = Annotated[DFESettings, Depends(get_app_settings)]


def secrets_store(request: Request) -> DfeSecrets:
    """The app's one store for the secrets the engine mints, built at startup.

    Raises:
        ProblemError: 503 when the app was built without one.
    """
    store = getattr(request.app.state, "dfe_secrets", None)
    if store is None:
        raise ProblemError(
            503,
            "no secrets backend is configured; set DFE_ENGINE_SECRETS_PROVIDER",
            code="secrets_unavailable",
        )
    return store


def ttl_settings(request: Request, settings: DFESettings) -> DFESettings:
    """*settings* carrying the admin's default TTL, for a path that builds table DDL.

    Blocking: it reads the deploy repo, so call it off the event loop.
    """
    return effective_settings(settings, getattr(request.app.state, "gitcrud", None))


# -- Registry lifecycle ----------------------------------------

_registries: dict[str, Any] = {}


def bootstrap_registries(
    settings: DFESettings, gitcrud: Any | None = None, forge: Any | None = None
) -> None:
    """Initialize singleton registries on startup. Called from lifespan.

    ``gitcrud`` (the Governed Ops engine over the deploy repo, when gitops is
    enabled) makes the deploy repo the SSoT for sources (``config/sources/``),
    hunts (``config/hunts/``) and rules (``config/rules/``). Without it each
    registry falls back to its plain YAML directory. ``forge`` opens the review
    PR when the deployment posture refuses a direct commit.
    """
    from dfe_engine.gitcrud.routing import WritePosture

    # Source and derived-schema writes take the same review path as hunts and rules.
    posture = WritePosture.from_settings(settings, forge=forge)

    if settings.schemas.schemas_dir:
        from dfe_engine.schema.registry import SchemaRegistry
        from dfe_engine.settings import e2e_routes_enabled

        # Fixture schemas are visible only where the e2e seed routes are mounted.
        fixtures = settings.schemas.e2e_schema_fixtures_dir if e2e_routes_enabled(settings) else ""
        _registries["meta_schema"] = SchemaRegistry(
            schemas_directory=settings.schemas.schemas_dir,
            fixtures_directory=fixtures or None,
            crud=gitcrud,
            posture=posture,
        )

    # A derived schema is a deployment's own artefact, so it follows the sources
    # into the deploy repo when gitops is on and sits under the schemas tree
    # otherwise.
    if gitcrud is not None or settings.schemas.schemas_dir:
        from dfe_engine.schema.derived_registry import DerivedSchemaRegistry

        _registries["derived_schema"] = DerivedSchemaRegistry.from_settings(
            settings, crud=gitcrud, posture=posture
        )

    if gitcrud is not None or settings.source.sources_dir:
        from dfe_engine.source.registry import SourceRegistry

        _registries["source"] = SourceRegistry(
            sources_directory=settings.source.sources_dir or None,
            crud=gitcrud,
            posture=posture,
        )

    if settings.services.config_yaml_dir:
        from dfe_engine.services.registry import ServiceConfigRegistry

        _registries["service_config"] = ServiceConfigRegistry(
            config_directory=settings.services.config_yaml_dir
        )

    # With no operator directory the shipped maps still load, read-only.
    from dfe_engine.fieldmap.registry import FieldMapRegistry

    _registries["fieldmap"] = FieldMapRegistry(field_maps_directory=settings.fieldmap.fieldmaps_dir)

    # The hunt runner reads hunts and rules off a git-sync of the deploy repo, so
    # with gitops on they are governed there rather than in a directory only the
    # engine pod can see (dfe-infra#212).
    from dfe_engine.hunts.deploy_repo import deploy_store

    if gitcrud is not None or settings.hunts.rules_dir:
        from dfe_engine.hunts.rule_registry import RuleRegistry

        _registries["rules"] = RuleRegistry(
            rules_directory=settings.hunts.rules_dir or None,
            deploy_repo=deploy_store(gitcrud, "rules", settings=settings, forge=forge),
        )

    hunt_dir = settings.hunts.hunt_dir
    if gitcrud is not None or hunt_dir:
        from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
        from dfe_engine.hunts.schedule_mode import stored_mode
        from dfe_engine.hunts.schedule_publish import StoredHuntSchedule

        # A runner scaled to zero publishes nothing, so the engine keeps the schedule KEDA reads.
        rules = _registries.get("rules")
        schedule = StoredHuntSchedule(
            settings,
            client=lambda: get_interactive_clickhouse_client(settings),
            rules_dir=rules.directory if rules is not None else settings.hunts.rules_dir,
            reading=gitcrud.reading if gitcrud is not None else nullcontext,
            mode=lambda: stored_mode(gitcrud).mode,
        )
        _registries["hunt_schedule"] = schedule
        _registries["hunt_configs"] = HuntConfigRegistry(
            hunts_directory=hunt_dir or None,
            deploy_repo=deploy_store(gitcrud, "hunts", settings=settings, forge=forge),
            on_change=schedule.publish,
        )

    if settings.hunts.alert_destinations_dir:
        from dfe_engine.hunts.alert import AlertDestinationRegistry

        # The URLs go to the secrets backend the hunt runner reads, and the directory keeps the rest.
        alerts = AlertDestinationRegistry(
            secrets=build_secrets(settings.secrets),
            directory=settings.hunts.alert_destinations_dir,
            mirror=build_secret_mirror(
                settings.hunts.alert_destinations_secret,
                settings.outbound_tls("kubernetes").exception,
            ),
        )
        _registries["alert_destinations"] = alerts
        try:
            alerts.sync_mirror()
        except SecretsError as exc:  # the API server may come up after the engine
            logger.warning("alert destinations not mirrored at startup", error=str(exc))


def shutdown_registries() -> None:
    """Cleanup registries on shutdown. Called from lifespan."""
    for _name, reg in list(_registries.items()):
        if hasattr(reg, "close"):
            reg.close()
    _registries.clear()


def get_schema_registry():
    """FastAPI dependency: resolve SchemaRegistry singleton (meta schemas)."""
    reg = _registries.get("meta_schema")
    if reg is None:
        raise ProblemError(
            503,
            "SchemaRegistry not initialized -- set DFE_ENGINE_SCHEMAS_DIR (schemas.schemas_dir)",
            code="not_configured",
        )
    return reg


def get_schema_registry_optional():
    """Optional SchemaRegistry (the e2e schema seed writes through it)."""
    return _registries.get("meta_schema")


def get_derived_schema_registry():
    """FastAPI dependency: resolve the DerivedSchemaRegistry singleton."""
    reg = _registries.get("derived_schema")
    if reg is None:
        raise ProblemError(
            503,
            "DerivedSchemaRegistry not initialized -- set DFE_ENGINE_SCHEMAS_DIR "
            "(schemas.schemas_dir) or enable gitops",
            code="not_configured",
        )
    return reg


def get_source_registry():
    """FastAPI dependency: resolve SourceRegistry singleton."""
    reg = _registries.get("source")
    if reg is None:
        raise ProblemError(
            503,
            "SourceRegistry not initialized -- set DFE_ENGINE_SOURCES_DIR",
            code="not_configured",
        )
    return reg


def get_source_registry_optional():
    """Optional SourceRegistry (for callers that must work without one configured)."""
    return _registries.get("source")


def get_service_config_registry():
    """FastAPI dependency: resolve ServiceConfigRegistry singleton."""
    reg = _registries.get("service_config")
    if reg is None:
        raise ProblemError(
            503,
            "ServiceConfigRegistry not initialized -- set DFE_ENGINE_SERVICES_CONFIG_YAML_DIR",
            code="not_configured",
        )
    return reg


def get_field_map_registry():
    """FastAPI dependency: resolve FieldMapRegistry singleton."""
    reg = _registries.get("fieldmap")
    if reg is None:
        raise ProblemError(
            503,
            "FieldMapRegistry not initialized -- set DFE_ENGINE_FIELDMAPS_DIR",
            code="not_configured",
        )
    return reg


def get_field_map_registry_optional():
    """Optional FieldMapRegistry, for a build that renders views with or without one."""
    return _registries.get("fieldmap")


def get_alert_destinations_registry():
    """FastAPI dependency: resolve the AlertDestinationRegistry singleton."""
    reg = _registries.get("alert_destinations")
    if reg is None:
        raise ProblemError(
            503,
            "Alert destinations not initialized -- set DFE_ENGINE_HUNTS_ALERT_DESTINATIONS_DIR",
            code="not_configured",
        )
    return reg


def get_alert_destinations_registry_optional():
    """Optional AlertDestinationRegistry (for hunt delete cascade)."""
    return _registries.get("alert_destinations")


def get_rule_registry():
    """FastAPI dependency: resolve RuleRegistry singleton."""
    reg = _registries.get("rules")
    if reg is None:
        raise ProblemError(
            503,
            "RuleRegistry not initialized -- set DFE_ENGINE_HUNTS_RULES_DIR (hunts.rules_dir)",
            code="not_configured",
        )
    return reg


def get_rule_registry_optional():
    """Optional RuleRegistry (for checking the rule files a hunt names)."""
    return _registries.get("rules")


def get_hunt_config_registry():
    """FastAPI dependency: resolve HuntConfigRegistry singleton."""
    reg = _registries.get("hunt_configs")
    if reg is None:
        raise ProblemError(
            503,
            "HuntConfigRegistry not initialized -- set DFE_ENGINE_HUNTS_DIR (hunts.hunt_dir)",
            code="not_configured",
        )
    return reg


def get_hunt_config_registry_optional():
    """Optional HuntConfigRegistry (for an org change the hunts naming the org follow)."""
    return _registries.get("hunt_configs")


SchemaReg = Annotated[Any, Depends(get_schema_registry)]
DerivedSchemaReg = Annotated[Any, Depends(get_derived_schema_registry)]
SourceReg = Annotated[Any, Depends(get_source_registry)]
OptionalSourceReg = Annotated[Any | None, Depends(get_source_registry_optional)]
ServiceConfigReg = Annotated[Any, Depends(get_service_config_registry)]
FieldMapReg = Annotated[Any, Depends(get_field_map_registry)]
AlertDestRegistry = Annotated[Any, Depends(get_alert_destinations_registry)]
OptionalAlertDestRegistry = Annotated[Any | None, Depends(get_alert_destinations_registry_optional)]
RuleReg = Annotated[Any, Depends(get_rule_registry)]
OptionalRuleReg = Annotated[Any | None, Depends(get_rule_registry_optional)]
HuntConfigReg = Annotated[Any, Depends(get_hunt_config_registry)]
OptionalHuntConfigReg = Annotated[Any | None, Depends(get_hunt_config_registry_optional)]


# -- ClickHouse client -----------------------------------------


def get_clickhouse_client(settings: Settings) -> Any:
    """FastAPI dependency: resolve a pooled ClickHouse client wrapper.

    Returns a ``ClickHouseClientWrapper`` whose ``execute()`` accepts
    clickhouse-connect ``parameters={...}`` server-side binding. Tests
    override this via ``app.dependency_overrides`` to inject a fake client.
    """
    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
    from dfe_engine.settings import get_clickhouse_config

    manager = ClickHouseManager.get_instance(get_clickhouse_config(settings))
    return manager.get_clickhouse_client()


def get_interactive_clickhouse_client(settings: Settings) -> Any:
    """The pooled client wrapper, giving up on a down server within ``interactive_budget_seconds``.

    For a read a console request waits on: an unreachable ClickHouse raises
    ``ServiceUnavailable`` in seconds instead of after the data-plane budget.
    """
    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
    from dfe_engine.settings import get_clickhouse_config

    manager = ClickHouseManager.get_instance(get_clickhouse_config(settings))
    return manager.get_bounded_client(settings.clickhouse.interactive_budget_seconds)


ClickHouseClient = Annotated[Any, Depends(get_clickhouse_client)]
InteractiveClickHouseClient = Annotated[Any, Depends(get_interactive_clickhouse_client)]


# -- Authentication --------------------------------------------


def _get_client_ip(request: Request) -> str | None:
    """Caller address for the audit trail.

    ForwardedHeadersMiddleware, the app's outermost middleware, has already set
    ``request.client``: the TCP peer, or behind a peer ``api.forwarded_allow_ips``
    trusts, the right-most X-Forwarded-For entry that is not itself a trusted
    proxy. No header is read here, so every caller records the address that one
    rule decided. ``auth.trust_proxy_auth_headers`` governs the X-Oidc-* identity
    headers only.
    """
    return request.client.host if request.client else None


class GroupResolution(NamedTuple):
    """Roles, org memberships, and scoped grants resolved from groups, and the groups matched."""

    roles: list[str]
    org_ids: list[str]
    grants: list[ScopedGrant]
    groups: list[str]
    """Names of the stored groups the identifiers resolved to, which the roles came from."""


def _proxy_provider_is_manual(*, request: Request, settings: DFESettings) -> bool:
    """Whether the provider the gateway's OIDC headers speak for is registered in ``manual`` group mode."""
    registry = getattr(request.app.state, "oidc_provider_registry", None)
    if registry is None:
        return False
    provider = registry.get(settings.auth.proxy_provider)
    return provider is not None and provider.groups.mode == "manual"


def _resolve_group_grants(
    groups: list[str],
    group_store: GroupStore,
) -> GroupResolution:
    """Resolve roles, org_ids, scoped grants and the matched groups from group identifiers.

    The identifiers are ones an operator chose -- the group names an API key or a
    group file carries, or the names an IdP assertion was already resolved to by
    :func:`~dfe_engine.auth.membership.linked_groups`. An IdP's raw assertion never
    comes here, because a name it sends would take the stored group of that name.
    Each identifier is looked up by group NAME first, then by provider
    ``source_id``. Unknown identifiers are silently skipped (no error -- the user
    just gets fewer roles). A system group's roles bind at system scope. An
    org-scoped group's roles bind at that org's scope only. org_ids collects the
    caller's org memberships (the owning org of each org-scoped group, plus each
    group's org_ids list).
    """
    found: list[Group] = []
    # The source_id index is built only when a name misses, so name-only lookups pay nothing for it.
    source_index: dict[str, Group] | None = None
    for group_name in groups:
        group = group_store.get(group_name)
        if group is None:
            if source_index is None:
                source_index = group_store.by_source_id()
            group = source_index.get(group_name)
        if group is not None:
            found.append(group)
    return _grants_of(found)


def _grants_of(groups: Iterable[Group]) -> GroupResolution:
    """The roles, org memberships and scoped grants *groups* carry, and their names.

    A system group's roles bind at system scope. An org-scoped group's roles bind at
    that org's scope only, and the group's owning org and ``org_ids`` are its orgs.
    """
    roles: set[str] = set()
    org_ids: set[str] = set()
    matched: set[str] = set()
    grants: list[ScopedGrant] = []
    seen_grants: set[ScopedGrant] = set()
    for group in groups:
        matched.add(group.name)
        scope_org = group.scope_org
        scope = Scope(type="org", id=scope_org) if scope_org else Scope()
        claimed = group.org_markers
        org_ids.update(claimed)
        for role in group.roles:
            if (role == ORG_ADMIN_ROLE) and (not (scope_org)):
                # Bound at system scope it would administer every org, so it grants nothing there.
                continue
            roles.add(role)
            grant = ScopedGrant(role=role, scope=scope, org_ids=claimed)
            if grant not in seen_grants:
                seen_grants.add(grant)
                grants.append(grant)
    return GroupResolution(sorted(roles), sorted(org_ids), grants, sorted(matched))


def groups_granting(identifiers: list[str], group_store: GroupStore) -> list[str]:
    """The names of the stored groups a session's roles come from.

    The lookup :func:`_resolve_group_grants` makes, so an identifier that names one
    group and is another's provider ``source_id`` resolves to the group it names alone.

    Args:
        identifiers: The session's group names or IdP-asserted provider ids.
        group_store: The group store.

    Returns:
        Sorted group names, each once.
    """
    return _resolve_group_grants(identifiers, group_store).groups


def bound_account(request: Request, user_id: str) -> Any:
    """The account :func:`account_for_session_subject` binds *user_id* to, or None."""
    account_store = getattr(request.app.state, "account_store", None)
    if account_store is None:
        return None
    return account_for_session_subject(account_store, user_id)


def is_own_account(*, request: Request, user: AuthContext, username: str) -> bool:
    """Whether *username* is the caller's own account, whichever subject its session carries."""
    if username == user.user_id:
        return True
    bound = bound_account(request, user.user_id)
    return (bound is not None) and (bound.username == username)


def get_role_config(request: Request) -> RoleConfig:
    """The role definitions ``authorize()`` reads: the live copy role writes refresh, else the shipped ones."""
    return live_role_config(request) or RoleConfig.load_builtin()


def provider_bindings(request: Request) -> dict[str, str]:
    """``auth.source_provider_bindings``, or none while settings are not yet on the app."""
    settings: DFESettings | None = getattr(request.app.state, "settings", None)
    return settings.auth.source_provider_bindings if settings is not None else {}


def bound_org(*, account_org: str, request: Request) -> str:
    """The org an account naming *account_org* is bound to: your org when it names none.

    Your org is the name this replica last read or wrote, so a request never waits on the deploy repo for it. Empty while none is known, so single-org reads are refused rather than guessed.
    """
    if account_org:
        return account_org
    registry = getattr(request.app.state, "org_registry", None)
    if registry is None:
        return ""
    return (registry.home_name_known()) or ("")


def resolve_live_grants_for_user(
    request: Request, user_id: str, *, groups: Sequence[Group] | None = None
) -> GroupResolution:
    """Resolve roles/org_ids/grants from the bound account's groups, never a token claim.

    The account is the one :func:`account_for_session_subject` binds, so a subject that
    binds none, an API-key subject among them, resolves to nothing. The resolution's
    ``groups`` are the ones the account holds (:func:`groups_held`) less any its org may not (:func:`org_role_groups_held`). *groups* is every
    stored group when the caller has listed them for this request. Otherwise they are
    listed here, once.
    """
    group_store: GroupStore | None = getattr(request.app.state, "group_store", None)
    account = bound_account(request, user_id)
    if group_store is None or account is None:
        return GroupResolution([], [], [], [])
    listed = group_store.list() if groups is None else groups
    held = groups_held_by(
        account.username,
        account.groups,
        account.source_provider,
        listed,
        bindings=provider_bindings(request),
        identities=account.identities,
    )
    # Fail closed: however an org account came to hold a group, its grants stay inside its org.
    held = org_role_groups_held(
        account_org=account.org, groups=held, home_org=bound_org(account_org="", request=request)
    )
    return _grants_of(held)


def _person_behind(*, record: Any, store: Any) -> Any:
    """The account *record* stands for: itself, or the one a link record points at while that account still lists the sign-in."""
    if not (record.is_link_record):
        return record
    return linked_person(record=record, store=store)


def account_for_session_subject(store: Any, user_id: str):
    """Look up the store account a session subject is bound to.

    Tries the raw subject first, then the JIT-sanitised stem an OIDC login
    writes, so a JWT ``sub`` of ``alice@example.com`` matches
    ``alice-example-com.yaml``. The stem reaches only an account an IdP owns (a
    JIT shadow or a SCIM record): a local credential answers to its own name
    alone, so ``Bob`` never binds the local ``bob``. An API-key subject binds no
    account. Several subjects sanitise to one stem, and a subject can be
    another's stem, so an account that records another subject is not this
    session's whichever lookup found it. A link record binds the account it points
    at, one hop, and nothing once that account no longer lists the sign-in.
    """
    if user_id.startswith((API_KEY_SUBJECT_PREFIX, RECOVERY_SUBJECT_PREFIX)):
        return None
    account = store.get(user_id)
    if account is not None:
        if account.subject and account.subject != user_id:
            return None
        return _person_behind(record=account, store=store)
    from dfe_engine.auth.jit import JitProvisioner

    stem = JitProvisioner.sanitise_username(user_id)
    if not stem or stem == user_id:
        return None
    shadow = store.get(stem)
    if shadow is None or not shadow.source_provider:
        return None
    if shadow.subject and shadow.subject != user_id:
        return None
    return _person_behind(record=shadow, store=store)


def require_local_account_enabled(request: Request, user_id: str) -> Any:
    """Reject a session when the account it is bound to is disabled or blocked.

    The account is the one :func:`account_for_session_subject` binds, so a
    subject that binds none (an API key, a username with no record) passes. An
    account stored under the raw subject still refuses when disabled or blocked
    even where it records another subject and so is not bound.

    Returns:
        The session's store account, or None when it has none.
    """
    bound, named = session_accounts(request, user_id)
    refuse_denied_account(account=named, request=request)
    return bound


def session_accounts(request: Request, user_id: str) -> tuple[Any, Any]:
    """The account *user_id*'s session binds, and the one its state is read from.

    A disabled or blocked account refuses every token that names it, bound or not,
    so the second is the bound account, else the one stored under the raw subject.
    """
    account_store = getattr(request.app.state, "account_store", None)
    if account_store is None:
        return None, None
    bound = account_for_session_subject(account_store, user_id)
    return bound, bound or account_store.get(user_id)


def org_session_denied(*, org: str, request: Request) -> tuple[str, str] | None:
    """``(code, message)`` when *org* is a registered org that is disabled or does not load, else None."""
    registry = getattr(request.app.state, "org_registry", None)
    if (not (org)) or (registry is None):
        return None
    try:
        record = registry.get(org)
    except UnreadableOrgError:
        return "org_unreadable", "Your organisation's file does not load, so you can't sign in"
    if (record is None) or (record.enabled):
        return None
    return "org_disabled", "Your organisation is disabled"


def refuse_denied_account(*, account: Any, request: Request) -> None:
    """Raise the 401 naming why *account* may not hold a session, its own state first, then its org's."""
    if account is None:
        return
    # A disabled org blocks its accounts without touching their own flags, so enabling it restores them as they were.
    denied = account.session_denied() or org_session_denied(org=account.org, request=request)
    if denied is None:
        return
    code, message = denied
    raise ProblemError(
        status.HTTP_401_UNAUTHORIZED, message, code=code, headers={"WWW-Authenticate": "Bearer"}
    )


def recovery_context(request: Request, user_id: str, *, email: str | None = None) -> AuthContext:
    """The context of a break-glass or recovery-token session, once the gate lets its route through.

    It carries no roles, groups or orgs, so an authorisation check anywhere refuses
    it as well (:mod:`dfe_engine.api.recovery_session`).

    Raises:
        ProblemError: 403 ``recovery_session`` on any route but the two it may call.
    """
    refuse_outside_recovery(request, user_id)
    return AuthContext(
        user_id=user_id,
        email=email,
        recovery_session=True,
        request_id=request.headers.get("X-Request-ID"),
        client_ip=_get_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )


async def _recovery_token_session(
    request: Request, user_id: str, claims: dict[str, Any], client_ip: str | None
) -> AuthContext:
    """The recovery session a recovery token opened, while the deploy repo still says it is open.

    Rotation and sign-out clear the token's session there, so either ends it.

    Raises:
        ProblemError: 401 ``session_ended`` once it has ended, else what
            :func:`recovery_context` raises.
    """
    crud = getattr(request.app.state, "gitcrud", None)
    marker = claims.get(SESSION_CLAIM)
    token_id = user_id.removeprefix(RECOVERY_SUBJECT_PREFIX)
    live = (
        crud is not None
        and isinstance(marker, str)
        and await run_blocking(recovery_tokens.session_live, crud, token_id, marker)
    )
    if not live:
        audit_login_denied(user_id, "jwt", client_ip, "session_ended")
        raise ProblemError(
            status.HTTP_401_UNAUTHORIZED,
            "This session has ended; sign in again",
            code="session_ended",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.token_claims = claims
    return recovery_context(request, user_id)


def throttled(request: Request, wait: int) -> ProblemError:
    """The 429 a sign-in or password check answers while its caller must wait, counted."""
    metrics = getattr(request.app.state, "api_metrics", None) or ApiMetrics()
    route = str(getattr(request.scope.get("route"), "path", "")) or "unknown"
    metrics.sign_in_throttled(route)
    return ProblemError(
        429,
        f"Too many failed attempts; try again in {wait} seconds",
        code="too_many_attempts",
        headers={"Retry-After": str(wait)},
    )


def accept_connector_key(request: Request) -> None:
    """FastAPI dependency for the SCIM routes: take an API key sent in ``Authorization``, where IdP connectors put it."""
    sent = request.headers.get("Authorization", "").strip()
    scheme, _, token = sent.partition(" ")
    key = token.strip() if scheme.lower() == "bearer" else sent
    if key.startswith(f"{KEY_PREFIX}_"):
        request.state.connector_key = key


async def get_current_user(request: Request) -> AuthContext:
    """Authenticate the request via one of four paths (checked in order).

    1. OIDC headers (X-Oidc-Subject) -- set by Envoy Gateway, trusted only
       when auth.trust_proxy_auth_headers is set (else ignored, fail closed)
    2. API key (X-API-Key) -- machine-to-machine. The SCIM routes also take it in
       Authorization (:func:`accept_connector_key`)
    3. JWT Bearer token -- standalone/Docker users
    4. Auth disabled -- dev/test root context

    When ``auth.enabled=False`` (default on, and off only in a dev posture), returns
    a root AuthContext that bypasses authorization if no credentials are provided.
    """
    # No auth.login.success here: this runs on every request and creates no
    # session, so the login audit belongs to the credential exchange
    # (POST /auth/login, GET /auth/oidc/{provider}/callback).
    settings: DFESettings = request.app.state.settings
    request_id = request.headers.get("X-Request-ID")
    client_ip = _get_client_ip(request)
    user_agent = request.headers.get("User-Agent")

    # -- Path 1: OIDC headers (Envoy Gateway) --------------------
    # SECURITY: X-Oidc-* are trusted ONLY when the deployment declares it runs
    # behind a trusted proxy that authenticates the user and injects them
    # (auth.trust_proxy_auth_headers). Unfronted, these headers are
    # client-spoofable -> auth bypass + privilege escalation, so when the gate
    # is off we ignore them (fail closed) and fall through to API-key / JWT.
    oidc_subject = request.headers.get("X-Oidc-Subject")
    if oidc_subject and settings.auth.trust_proxy_auth_headers:
        oidc_email = request.headers.get("X-Oidc-Email") or None
        raw_groups = request.headers.get("X-Oidc-Groups", "")
        asserted = [g.strip() for g in raw_groups.split(",") if g.strip()]
        if _proxy_provider_is_manual(request=request, settings=settings):
            # A manual provider's membership is managed in the engine, so the gateway's groups grant nothing.
            asserted = []
        group_store: GroupStore | None = getattr(request.app.state, "group_store", None)
        # Each listing reads every group file, so the login check and the roles share one.
        listed = group_store.list() if group_store is not None else None

        # JIT provisioning -- create shadow account on first OIDC login
        jit = getattr(request.app.state, "jit_provisioner", None)
        if jit:
            try:
                # The configured provider, not the protocol: a deployment running
                # this path AND the RP callback must stamp one name for one IdP,
                # or the guard reads its second path as another identity.
                await jit.finish_earlier_deletes(oidc_subject)
                jit.ensure_account(
                    oidc_subject,
                    asserted,
                    settings.auth.proxy_provider,
                    email=oidc_email or "",
                    groups=listed,
                )
            except (JitIdentityCollisionError, JitSubjectUnusableError) as exc:
                # Ordered before the catch-all: a refused identity is a 401, not a 503.
                audit_login_denied(oidc_subject, "oidc", client_ip, exc.reason)
                raise ProblemError(
                    status.HTTP_401_UNAUTHORIZED,
                    str(exc),
                    code="unauthorized",
                    headers={"WWW-Authenticate": "Bearer"},
                ) from exc
            except (JitAccountUnavailableError, JitNoRoleError) as exc:
                audit_login_denied(oidc_subject, "oidc", client_ip, exc.reason)
                raise ProblemError(
                    status.HTTP_401_UNAUTHORIZED,
                    str(exc),
                    code=exc.reason,
                    headers={"WWW-Authenticate": "Bearer"},
                ) from exc
            except Exception as exc:
                # A session with no account behind it cannot be disabled locally. The text names store paths, so only its class is logged.
                logger.error(
                    "JIT provisioning failed", user_id=oidc_subject, **describe_http_error(exc)
                )
                audit_jit_failed(oidc_subject, exc)
                raise ProblemError(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "The login could not be recorded. Try again.",
                    code="service_unavailable",
                ) from exc

        bound = require_local_account_enabled(request, oidc_subject)
        if bound is not None and bound.username == BREAKGLASS_USERNAME:
            return recovery_context(request, oidc_subject, email=oidc_email)
        # The token path's resolution, so a member an operator added by hand holds the group here too.
        live = resolve_live_grants_for_user(request, oidc_subject, groups=listed)
        logger.debug("OIDC auth", user_id=oidc_subject, groups=live.groups, roles=live.roles)
        # A linked sign-in's session is its account's, as a token minted for it says.
        linked = bound is not None and linked_through(account=bound, subject=oidc_subject)
        return AuthContext(
            org_id=bound_org(account_org=bound.org, request=request) if bound is not None else "",
            user_id=bound.session_subject if linked else oidc_subject,
            email=oidc_email,
            roles=live.roles,
            grants=live.grants,
            groups=live.groups,
            org_ids=live.org_ids,
            request_id=request_id,
            client_ip=client_ip,
            user_agent=user_agent,
            # From the record checked above, so a refresh never mints from a later read.
            session_marker=bound.session_marker() if bound is not None else None,
        )

    # -- Path 2: API key -----------------------------------------
    api_key_header = request.headers.get("X-API-Key") or getattr(request.state, "connector_key", "")
    if api_key_header:
        api_key_store: APIKeyStore = request.app.state.api_key_store
        key_meta, reason = api_key_store.verify_detailed(api_key_header)
        if key_meta is None:
            audit_login_denied(
                api_key_header[:16] + "...",
                "api_key",
                client_ip,
                reason,
            )
            # disabled_key/expired_key are only reported once the hash check has
            # proven the caller holds the real key, so the specific message
            # tells them nothing they did not already have.
            message = {
                "expired_key": "API key expired",
                "disabled_key": "API key disabled",
            }.get(reason, "Invalid API key")
            raise ProblemError(status.HTTP_401_UNAUTHORIZED, message, code="unauthorized")
        org_denied = org_session_denied(org=key_meta.org, request=request)
        if org_denied is not None:
            audit_login_denied(key_meta.name, "api_key", client_ip, org_denied[0])
            raise ProblemError(status.HTTP_401_UNAUTHORIZED, org_denied[1], code=org_denied[0])
        group_store = request.app.state.group_store
        key_groups = key_meta.groups
        home = bound_org(account_org="", request=request)
        if (key_meta.org) and (key_meta.org != home):
            # An org-bound key holds only its org's admin or viewer groups, by name, as an org account does.
            allowed = {
                group.name
                for group in org_role_groups_held(
                    account_org=key_meta.org, groups=group_store.list(), home_org=home
                )
            }
            key_groups = [name for name in key_groups if name in allowed]
        resolution = _resolve_group_grants(key_groups, group_store)
        roles, org_ids = resolution.roles, resolution.org_ids
        logger.debug(
            "API key auth",
            key_name=key_meta.name,
            groups=key_groups,
            roles=roles,
        )
        return AuthContext(
            org_id=key_meta.org,
            user_id=f"{API_KEY_SUBJECT_PREFIX}{key_meta.name}",
            roles=roles,
            grants=resolution.grants,
            groups=key_groups,
            org_ids=org_ids,
            request_id=request_id,
            client_ip=client_ip,
            user_agent=user_agent,
        )

    # -- Path 3: JWT Bearer token --------------------------------
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:]

        from jwt.exceptions import InvalidTokenError

        try:
            payload = request.app.state.jwt_authority.verify(token)
        except InvalidTokenError as e:
            # A caller can repeat this, so the reason line is rate-limited, not the audit line.
            reason = type(e).__name__
            reference = failure_reference()
            audit_login_denied("unknown", "jwt", client_ip, reason, reference=reference)
            metrics = getattr(request.app.state, "api_metrics", None) or ApiMetrics()
            metrics.bearer_token_refused(reason)
            raise backend_failure(
                status.HTTP_401_UNAUTHORIZED,
                "unauthorized",
                "Invalid token",
                e,
                event="bearer token refused",
                headers={"WWW-Authenticate": "Bearer"},
                reference=reference,
                limit=getattr(request.app.state, "bearer_refused_log", None),
            ) from e

        jwt_user_id = payload.get("sub", "")
        jwt_email = payload.get("email") or None
        if jwt_user_id.startswith(RECOVERY_SUBJECT_PREFIX):
            return await _recovery_token_session(request, jwt_user_id, payload, client_ip)
        account, named = session_accounts(request, jwt_user_id)
        # Ended first: a token whose session is over learns nothing of the account's state.
        if session_ended(account, payload):
            audit_login_denied(jwt_user_id, "jwt", client_ip, "session_ended")
            raise ProblemError(
                status.HTTP_401_UNAUTHORIZED,
                "This session has ended; sign in again",
                code="session_ended",
                headers={"WWW-Authenticate": "Bearer"},
            )
        refuse_denied_account(account=named, request=request)
        # The refresh route carries the session's sign-in time forward from these.
        request.state.token_claims = payload
        if account is not None and account.username == BREAKGLASS_USERNAME:
            # Decided by the account, not the token, so no break-glass token holds more.
            return recovery_context(request, jwt_user_id, email=jwt_email)
        refuse_until_password_changed(request, account)
        if account is not None and account.password_change_required:
            # Its token carries no roles, groups or orgs, so neither does the session.
            return AuthContext(
                user_id=jwt_user_id,
                email=jwt_email,
                request_id=request_id,
                client_ip=client_ip,
                user_agent=user_agent,
            )
        # The token's org_id, roles, groups and org_ids claims grant nothing: the bound account decides.
        live = resolve_live_grants_for_user(request, jwt_user_id)
        return AuthContext(
            org_id=bound_org(account_org=account.org, request=request)
            if account is not None
            else "",
            user_id=jwt_user_id,
            email=jwt_email,
            roles=live.roles,
            grants=live.grants,
            org_ids=live.org_ids,
            groups=live.groups,
            request_id=request_id,
            client_ip=client_ip,
            user_agent=user_agent,
        )

    # -- Path 4: Auth disabled (dev/test) ------------------------
    # Gated on the POSTURE as well as the flag. `auth.enabled` alone handed an
    # anonymous request roles=["admin"], and `env` defaults to "production" while
    # `auth.enabled` defaults to False, so the pairing that grants anonymous
    # admin was the out-of-the-box one. DFESettings rejects it at load now. This
    # is the second line, for anything holding a settings object that did not
    # come through that validator.
    if not settings.auth.enabled and is_dev_posture(settings.env):
        return AuthContext(org_id="default", user_id="dev", roles=["admin"])

    audit_login_denied("anonymous", "none", client_ip, "no_credentials")
    raise ProblemError(
        status.HTTP_401_UNAUTHORIZED,
        "Authentication required",
        code="unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


CurrentUser = Annotated[AuthContext, Depends(get_current_user)]


def requires_session(dependant: Dependant) -> bool:
    """Whether a route's dependency tree reaches :func:`get_current_user`.

    The whole tree is walked, so a route guarded only by ``require_action`` counts
    as well as one taking ``CurrentUser``.
    """
    pending = list(dependant.dependencies)
    while pending:
        dependency = pending.pop()
        if dependency.call is get_current_user:
            return True
        pending.extend(dependency.dependencies)
    return False


def guarded_operations(
    openapi: dict[str, Any], routes: Sequence[BaseRoute]
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(path, operation)`` for each operation in *openapi* a session guards.

    Each route is read as mounted, with its included routers' prefixes and
    dependencies, so a guard added at include time counts. A route the spec
    leaves out yields nothing.

    Args:
        openapi: The generated OpenAPI document.
        routes: The application's routes, included routers unexpanded.

    Yields:
        The operation's path in the spec and the operation object itself.
    """
    paths = openapi.get("paths", {})
    for route in iter_route_contexts(routes):
        path, methods = route.path_format, route.methods
        if not isinstance(route.original_route, APIRoute) or path is None or methods is None:
            continue
        if not requires_session(route.dependant):
            continue
        for method in methods:
            operation = paths.get(path, {}).get(method.lower())
            if operation is not None:
                yield path, operation


# -- Authorization ---------------------------------------------


def live_role_config(request: Request) -> RoleConfig | None:
    """The role definitions ``authorize()`` reads, which the roles API refreshes on every write."""
    return getattr(request.app.state, "role_config", None)


def scope_orgs(request: Request, scope: Scope | None) -> Callable[[], list[Any]] | None:
    """A read of the org registry when ``scope`` is one an org's markers decide, else None.

    A tenant-fenced system grant reaches an org scope, or a group an org owns, only
    through the orgs its group names, which ``authorize()`` resolves against the
    registry, and reads it only when such a grant is checked.
    """
    if scope is None or scope.type not in ("org", "group"):
        return None
    return lambda: registered_orgs(request)


def is_action_allowed(
    request: Request,
    user: AuthContext,
    action: str,
    *,
    scope: Scope | None = None,
) -> bool:
    """Non-raising authorize() for visibility filtering in handlers."""
    settings: DFESettings = request.app.state.settings
    return authorize(
        user,
        action,
        scope=scope,
        enabled=settings.auth.enabled,
        role_config=live_role_config(request),
        orgs=scope_orgs(request, scope),
    ).allowed


def allowed_at_system_or_own_org(request: Request, user: AuthContext, action: str) -> bool:
    """Whether ``action`` is allowed at system scope or in one of the caller's :func:`held_orgs`.

    A role bound at an org's scope grants nothing at system scope, so a system-scope
    check alone refuses every caller whose grant an org's group carries.

    Args:
        request: The request, for the settings, role definitions and org registry.
        user: The caller's auth context.
        action: The action to check.

    Returns:
        True when some grant the caller holds allows ``action`` there.
    """
    return is_action_allowed(request, user, action) or bool(held_orgs(request, user, action))


def reaches_org(*, action: str, org: str, request: Request, user: AuthContext) -> bool:
    """Whether the caller may take *action* on what *org* owns: across every org, or in *org* when it is an org other than yours.

    Empty *org*, or your org's name, is the platform's own, which only a caller acting across every org reaches.
    """
    if not (request.app.state.settings.auth.enabled):
        return True
    if reads_every_org(request, user, action):
        return True
    if (not (org)) or (org == bound_org(account_org="", request=request)):
        return False
    return org in {held.name for held in held_orgs(request, user, action)}


def refuse_unreachable_org(
    *, action: str, noun: str, org: str, request: Request, user: AuthContext
) -> None:
    """Refuse 403 when the caller may not take *action* on the *noun* of *org* (:func:`reaches_org`)."""
    if reaches_org(action=action, org=org, request=request, user=user):
        return
    target = f"{noun} of org {org!r}" if org else f"the platform's {noun}"
    reason = f"no role grants {action!r} over {target}"
    audit_permission_denied(user.user_id, action, user.roles, reason)
    raise AuthorizationError(f"Action '{action}' denied: {reason}")


def reads_every_org(request: Request, user: AuthContext, action: str) -> bool:
    """Whether a grant that may read across orgs (``platform_grants``) allows ``action``.

    Args:
        request: The request, for the role definitions.
        user: The caller's auth context.
        action: The action the read is gated on.

    Returns:
        True when the caller may take ``action`` across every org.
    """
    reader = platform_caller(user, role_config=live_role_config(request))
    return reader is not None and is_action_allowed(request, reader, action)


def registered_orgs(request: Request) -> list[Any]:
    """The org registry's entries, or none when the app carries no registry."""
    org_registry = getattr(request.app.state, "org_registry", None)
    return list(org_registry.list()) if org_registry is not None else []


def unreadable_orgs(request: Request) -> frozenset[str]:
    """The names of the orgs whose files do not load."""
    org_registry = getattr(request.app.state, "org_registry", None)
    return org_registry.unreadable() if org_registry is not None else frozenset()


def claims_unreadable_org(request: Request, user: AuthContext) -> bool:
    """Whether one of *user*'s orgs can't be told, while an org file does not load."""
    if not unreadable_orgs(request):
        return False
    orgs = registered_orgs(request)
    return not all(resolve_orgs([marker], orgs) for marker in user.org_ids)


def request_tenancy(request: Request) -> Tenancy:
    """The orgs and ingest credentials as they are now, for a compile this request runs."""
    return Tenancy.read(request.app.state.org_registry)


def refuse_unknown_orgs(request: Request, names: Iterable[str]) -> None:
    """Refuse a write naming an org the registry does not hold, where an empty name names none.

    Args:
        request: The request, for the org registry.
        names: The org names the write binds or reads.

    Raises:
        ProblemError: 422 ``unknown_org`` naming every unregistered org.
        UnreadableOrgError: Answered 503, a named org's file does not load.
    """
    names = list(names)
    if broken := sorted(unreadable_orgs(request).intersection(names)):
        raise UnreadableOrgError(broken)
    known = {org.name for org in registered_orgs(request)}
    unknown = [name for name in dict.fromkeys(names) if name and name not in known]
    if unknown:
        listed = ", ".join(f"'{name}'" for name in unknown)
        raise ProblemError(422, f"Not a registered org: {listed}", code="unknown_org")


def grant_orgs(grant: ScopedGrant, orgs: list[Any], role_config: RoleConfig) -> list[Any]:
    """The registered orgs a held read through ``grant`` reaches, as its group's ClickHouse user does.

    A grant bound at an org's scope reaches that org. A system grant of a platform
    role (:func:`~dfe_engine.auth.models.is_platform_role`) reaches every org. Any
    other system grant, ``org_viewer`` or a ``scoped`` role, reaches only the orgs its
    own group names (``ScopedGrant.org_ids``), never one another group names.

    Args:
        grant: One of the caller's grants.
        orgs: The org registry's entries.
        role_config: The role definitions ``authorize()`` reads.

    Returns:
        The orgs, in registry order.
    """
    if grant.scope.type == "org":
        return [org for org in orgs if org.name == grant.scope.id]
    if grant.scope.type != "system":
        return []
    if is_platform_role(grant.role, role_config):
        return list(orgs)
    return resolve_orgs(grant.org_ids, orgs)


def held_orgs(request: Request, user: AuthContext, action: str) -> list[Any]:
    """The registered orgs a held caller's ``action`` reaches through the grants holding it.

    An org counts only when a grant that allows ``action`` reaches it
    (:func:`grant_orgs`), so neither a grant bound at one org nor a tenant role bound
    system-wide opens an org that only another of the caller's groups names.

    Args:
        request: The request, for the settings, role definitions and org registry.
        user: The caller's auth context.
        action: The action the read is gated on.

    Returns:
        The orgs, in registry order.
    """
    registered = registered_orgs(request)
    if not request.app.state.settings.auth.enabled:
        return resolve_orgs(user.org_ids, registered)
    config = live_role_config(request) or RoleConfig.load_builtin()
    reached: set[str] = set()
    for grant in held_grants(user):
        if config.has_permission(grant.role, action):
            reached.update(org.name for org in grant_orgs(grant, registered, config))
    return [org for org in registered if org.name in reached]


def held_org_names(request: Request, user: AuthContext, action: str) -> set[str] | None:
    """The org names *user*'s ``action`` reaches, or None when it may read every org."""
    if not request.app.state.settings.auth.enabled or reads_every_org(request, user, action):
        return None
    return {org.name for org in held_orgs(request, user, action)}


def sees_relays(request: Request, user: AuthContext, action: str) -> bool:
    """Whether *user*'s ``action`` covers every org, as a relay credential's readers need."""
    return held_org_names(request, user, scopes_dict[action]) is None


def source_bound_detail(request: Request, user: AuthContext, exc: SourceBoundError) -> str:
    """*exc*'s text, naming the sites for a caller who may list them."""
    if not sees_relays(request, user, "org_read"):
        return str(exc)
    named = ", ".join(f"'{site}'" for site in exc.sites)
    return f"{exc}. Sites that write it: {named}"


def without_relay_reason(request: Request, user: AuthContext, exc: Exception) -> str | None:
    """What replaces *exc*'s text for a caller who may not know a relay credential exists.

    Returns:
        The replacement, None where *exc* says nothing of one or *user* may know.
    """
    if not isinstance(exc, RelayDeliveryError | SourceBoundError | SharedInstanceConflictError):
        return None
    if sees_relays(request, user, "org_read"):
        return None
    if isinstance(exc, SourceBoundError):
        return "This change can't be made to the source here"
    if isinstance(exc, SharedInstanceConflictError):
        told = shown_refusal(str(exc))
        return None if told == str(exc) else told
    if not exc.settings:
        return "This change can't be made here"
    return f"{', '.join(exc.settings)} can't be changed like this here"


def shown_bindings(request: Request, user: AuthContext, doc: Any) -> Any:
    """*doc* as *user* reads it, with no remote site they may not list."""
    return doc if sees_relays(request, user, "org_read") else without_relays(doc)


_SITES_REFUSAL = (
    "dfe-fetcher's signed_files.sites takes system scope: only a caller with org:read over "
    "every org can write it, or a mapping that holds it"
)
_SERVICE_REFUSAL = (
    "Moving deploy.service to or from dfe-fetcher takes system scope: only a caller with "
    "org:read over every org can do it"
)


def _is_fetcher_overlay(request: Request, overlay: str) -> bool:
    """Whether *overlay* is dfe-fetcher's, by its name or by the app it deploys."""
    if overlay.startswith(f"{FETCHER_SERVICE}-"):
        return True
    try:
        doc = request.app.state.gitcrud.get(HELMVARS_CLASS, overlay)
    except ResourceNotFoundError:
        return False
    return get_path(doc, DEPLOY_SERVICE_PATH) == FETCHER_SERVICE


def signed_sites_refusal(
    request: Request, user: AuthContext, overlay: str, changes: Iterable[tuple[str, Any]]
) -> str | None:
    """Why *user* may not write *changes* to *overlay*, None where they may.

    Judged on what is asked for alone, so the answer is the same whatever sites are stored.

    Args:
        request: The request, for the caller's grants and the deploy repo.
        user: The caller's auth context.
        overlay: The values overlay written.
        changes: Each path written with its value, None for a removal.
    """
    if sees_relays(request, user, "org_read"):
        return None
    fetcher = _is_fetcher_overlay(request, overlay)
    for path, value in changes:
        if writes_signed_sites(path, value, roots=fetcher):
            return _SITES_REFUSAL
        if path == "deploy" or f"{path}.".startswith(f"{DEPLOY_SERVICE_PATH}."):
            written: dict[str, Any] = {}
            set_path(written, path, value)
            if fetcher != (get_path(written, DEPLOY_SERVICE_PATH) == FETCHER_SERVICE):
                return _SERVICE_REFUSAL
    return None


def refuse_signed_sites(
    request: Request, user: AuthContext, overlay: str, changes: Iterable[tuple[str, Any]]
) -> None:
    """Refuse a write :func:`signed_sites_refusal` gives a reason for.

    Raises:
        ProblemError: 409 ``setting_refused``.
    """
    if refusal := signed_sites_refusal(request, user, overlay, changes):
        raise ProblemError(409, refusal, code="setting_refused")


def unheld_orgs(
    request: Request, user: AuthContext, action: str, names: Iterable[str]
) -> list[str]:
    """Those of *names* the caller's ``action`` doesn't reach, none for a platform caller."""
    if not request.app.state.settings.auth.enabled or reads_every_org(request, user, action):
        return []
    held = {org.name for org in held_orgs(request, user, action)}
    return [name for name in dict.fromkeys(names) if name and name not in held]


def refuse_unheld_orgs(
    request: Request, user: AuthContext, action: str, names: Iterable[str]
) -> None:
    """Refuse a write naming an org the caller's ``action`` doesn't reach (:func:`held_orgs`).

    An unregistered name gets the same answer, so the refusal never says which orgs exist.

    Raises:
        ProblemError: 403 ``org_not_granted`` naming every such org.
    """
    if unheld := unheld_orgs(request, user, action, names):
        listed = ", ".join(f"'{name}'" for name in unheld)
        reason = f"no role grants '{action}' over org {listed}"
        audit_permission_denied(user.user_id, action, user.roles, reason)
        raise ProblemError(403, f"Not an org you may read: {listed}", code="org_not_granted")


def held_tenant_ids(request: Request, user: AuthContext, action: str) -> list[str] | None:
    """The tenant ids a caller's reads are held to, or None when it may read every org.

    A caller is held unless :func:`reads_every_org` passes for ``action``. A held
    caller reads the tenant ids the ClickHouse row policy binds for its
    :func:`held_orgs`, and an empty list is refused, never read.

    Args:
        request: The request, for the role definitions and the org registry.
        user: The caller's auth context.
        action: The action the read is gated on.

    Returns:
        The caller's tenant ids, sorted, or None for a platform caller.
    """
    if reads_every_org(request, user, action):
        return None
    tenant_ids: set[str] = set()
    for org in held_orgs(request, user, action):
        tenant_ids.update(org_tenant_ids(org))
    return sorted(tenant_ids)


def granted_bound_org(request: Request, user: AuthContext, action: str) -> str:
    """The org a session's org-bound read is held to: the one its account is bound to.

    The binding grants nothing by itself. The caller must also read every org with
    ``action`` (:func:`reads_every_org`), or hold it among its :func:`held_orgs`.

    Args:
        request: The request, for the settings, role definitions and org registry.
        user: The caller's auth context.
        action: The action the read is gated on.

    Returns:
        The session's ``org_id``.

    Raises:
        ProblemError: 403 ``no_org`` for a session bound to no org, and 403
            ``org_not_granted`` for one bound to an org its groups do not grant.
    """
    if not request.app.state.settings.auth.enabled:
        return user.org_id
    if not user.org_id:
        raise ProblemError(
            403,
            "This read is held to one org, and the session's account is "
            "bound to none: bind the account to an org first",
            code="no_org",
        )
    if reads_every_org(request, user, action):
        return user.org_id
    if user.org_id not in {org.name for org in held_orgs(request, user, action)}:
        raise ProblemError(
            403,
            f"The session's account is bound to org '{user.org_id}', "
            "which none of its groups grants",
            code="org_not_granted",
        )
    return user.org_id


def check_action(
    request: Request,
    user: AuthContext,
    action: str,
    *,
    scope: Scope | None = None,
) -> None:
    """Handler-level RBAC check for scopes only known at request time.

    Use this (instead of the require_action dependency) when the target
    scope comes from the resource being touched - e.g. the stored scope
    of a group, or an org name in the path. Raises AuthorizationError
    exactly like require_action.
    """
    settings: DFESettings = request.app.state.settings
    result = authorize(
        user,
        action,
        scope=scope,
        enabled=settings.auth.enabled,
        role_config=live_role_config(request),
        orgs=scope_orgs(request, scope),
    )
    if not result.allowed:
        audit_permission_denied(user.user_id, action, user.roles, result.reason)
        raise AuthorizationError(f"Action '{action}' denied: {result.reason}")


def require_action(action: str, *, scope: Scope | None = None):
    """FastAPI dependency factory for RBAC enforcement.

    ``scope=None`` is a system-scope check (the historical behaviour).
    Pass a Scope for endpoints whose target scope is static. Use
    check_action() inside the handler when it depends on the request.

    The spec names ``action`` as ``x-scalo.action`` on every route this guards,
    so a UI, CLI or MCP client can hide what a caller cannot do.

    Usage::

        @router.post("/sources")
        async def create_source(
            user: CurrentUser,
            _auth: None = Depends(require_action("source:write")),
        ): ...
    """

    @permission(action)
    async def _check(
        request: Request,
        user: AuthContext = Depends(get_current_user),
        settings: DFESettings = Depends(get_app_settings),
    ) -> None:
        result = authorize(
            user,
            action,
            scope=scope,
            enabled=settings.auth.enabled,
            role_config=live_role_config(request),
            orgs=scope_orgs(request, scope),
        )
        if not result.allowed:
            audit_permission_denied(user.user_id, action, user.roles, result.reason)
            raise AuthorizationError(f"Action '{action}' denied: {result.reason}")

    return _check


def check_platform_action(request: Request, user: AuthContext, action: str) -> None:
    """Handler-level form of :func:`require_platform_action`, for an action known only at request time.

    Raises:
        AuthorizationError: No platform role grants ``action`` at system scope.
    """
    if request.app.state.settings.auth.enabled and not reads_every_org(request, user, action):
        reason = f"no role that reads across orgs grants '{action}' at scope 'system'"
        audit_permission_denied(user.user_id, action, user.roles, reason)
        raise AuthorizationError(f"Action '{action}' denied: {reason}")


def require_platform_action(action: str):
    """FastAPI dependency factory: ``action`` held at system scope through a platform role.

    For a route whose rows no handler holds to the caller's orgs, such as the API-key
    and SCIM routes. A system-bound ``scoped`` role passes :func:`require_action` and
    would read every org's rows there, so only a grant that reads across orgs
    (:func:`reads_every_org`) passes. The spec names ``action`` as ``x-scalo.action``,
    as :func:`require_action` does.
    """

    @permission(action)
    async def _check(
        request: Request,
        user: AuthContext = Depends(get_current_user),
    ) -> None:
        check_platform_action(request, user, action)

    return _check


def require_org_action(action: str):
    """FastAPI dependency factory: ``action`` held at the scope of the ``{org}`` in the path.

    For a resource an org owns, nested under ``/orgs/{org}``, so the one check
    reads its scope straight from the URL. The spec names ``action`` as
    ``x-scalo.action``, as :func:`require_action` does.
    """

    @permission(action)
    async def _check(
        request: Request,
        org: str,
        user: AuthContext = Depends(get_current_user),
    ) -> None:
        check_action(request, user, action, scope=Scope(type="org", id=org))

    return _check


def refuse_without_grant(*, reauth: str, request: Request, target: str, user: AuthContext) -> None:
    """Refuse 403 ``reauth_required`` unless *reauth* is the caller's live grant for *target*.

    An API-key session carries none and needs none: nobody is there to re-enter a password.
    """
    settings = request.app.state.settings
    if (not (settings.auth.enabled)) or (user.user_id.startswith(API_KEY_SUBJECT_PREFIX)):
        return
    authority = jwt_authority_for(settings)
    if (reauth) and (
        grant_allows(authority=authority, caller=user.user_id, target=target, token=reauth)
    ):
        return
    raise ProblemError(403, "Re-enter your password to make this change", code="reauth_required")


ReauthGrant = Annotated[
    str,
    Header(alias=REAUTH_HEADER, description="The grant POST /auth/reauth returned for this change"),
]


def require_reauth(*, kind: ReauthKind, param: str):
    """FastAPI dependency factory: the caller's re-auth grant for the *kind* the path parameter *param* names (:func:`refuse_without_grant`)."""

    async def _check(
        request: Request,
        reauth: ReauthGrant = "",
        user: AuthContext = Depends(get_current_user),
    ) -> None:
        target = grant_target(kind=kind, name=str(request.path_params.get(param, "")))
        refuse_without_grant(reauth=reauth, request=request, target=target, user=user)

    return _check


def require_setting_reauth(*, setting: str):
    """FastAPI dependency factory: the caller's re-auth grant for changing the system setting *setting*."""

    async def _check(
        request: Request,
        reauth: ReauthGrant = "",
        user: AuthContext = Depends(get_current_user),
    ) -> None:
        target = grant_target(kind="setting", name=setting)
        refuse_without_grant(reauth=reauth, request=request, target=target, user=user)

    return _check


require_account_reauth = require_reauth(kind="account", param="username")
require_api_key_reauth = require_reauth(kind="api_key", param="short_token")
require_credential_reauth = require_reauth(kind="credential", param="credential")
require_org_reauth = require_reauth(kind="org", param="name")
require_retention_setting_reauth = require_setting_reauth(setting="retention")
require_recovery_tokens_reauth = require_setting_reauth(setting="recovery-tokens")
require_ingest_listeners_reauth = require_setting_reauth(setting="ingest_listeners")


def clear_deleted_group(state: Any, name: str) -> None:
    """Clear the saved objects of the group just deleted, leaving them to the reconcile where that fails."""
    try:
        state.group_store.finish_delete(name)
    except SavedObjectsLeftError as exc:
        logger.warning(
            "saved objects of a deleted group are still stored, for a reconcile to clear",
            group=name,
            error=str(exc.__cause__ or exc),
        )
        trigger = getattr(state, "saved_objects_reconcile", None)
        if trigger is not None:
            trigger.request()


require_group_reauth = require_reauth(kind="group", param="name")
require_provider_reauth = require_reauth(kind="provider", param="name")
require_role_reauth = require_reauth(kind="role", param="name")
require_scim_group_reauth = require_reauth(kind="group", param="group_id")
require_scim_user_reauth = require_reauth(kind="account", param="user_id")


def check_own_org_action(request: Request, user: AuthContext, action: str) -> None:
    """Handler-level form of :func:`require_own_org_action`, for an action known only at request time.

    Raises:
        AuthorizationError: No role grants ``action`` at system scope or at one of the caller's orgs.
    """
    if not allowed_at_system_or_own_org(request, user, action):
        reason = f"no role grants '{action}' at scope 'system' or at any of the caller's orgs"
        audit_permission_denied(user.user_id, action, user.roles, reason)
        raise AuthorizationError(f"Action '{action}' denied: {reason}")


def require_own_org_action(action: str):
    """FastAPI dependency factory: ``action`` held at system scope or at one of the caller's orgs.

    For a read whose handler then holds the caller to the orgs it is allowed in
    (:func:`allowed_at_system_or_own_org`). The spec names ``action`` as
    ``x-scalo.action``, as :func:`require_action` does.
    """

    @permission(action)
    async def _check(
        request: Request,
        user: AuthContext = Depends(get_current_user),
    ) -> None:
        check_own_org_action(request, user, action)

    return _check


# -- JWT helpers ----------------------------------------------


# One JwtAuthority per distinct (secrets + jwt) config, reused: the app's
# app.state.jwt_authority and create_access_token resolve the SAME instance (hence
# the same signing key + kid), so a token minted here verifies at the app.
_authority_cache: dict[tuple, JwtAuthority] = {}


def jwt_authority_for(settings: DFESettings) -> JwtAuthority:
    """Get (or build) the ES384 JWT authority for these settings."""
    from dfe_engine.auth.jwt_authority import JwtAuthority

    s = settings.secrets
    a = settings.api
    # The whole secrets config keys the cache, so a field added to it cannot be left out.
    cache_key = (
        s.model_dump_json(),
        a.jwt_issuer,
        a.jwt_algorithm,
        a.jwt_key_path,
        a.jwt_expire_minutes,
    )
    authority = _authority_cache.get(cache_key)
    if authority is None:
        authority = JwtAuthority(
            build_secrets(s),
            issuer=a.jwt_issuer,
            algorithm=a.jwt_algorithm,
            key_path=a.jwt_key_path,
            expire_minutes=a.jwt_expire_minutes,
        )
        _authority_cache[cache_key] = authority
    return authority


def create_access_token(
    data: dict,
    settings: DFESettings,
    expires_delta: timedelta | None = None,
    *,
    now: int | None = None,
) -> str:
    """Create a signed ES384 DFE identity token (via the JWT authority).

    *now* is the issue time as epoch seconds, read from the clock when None.
    """
    return jwt_authority_for(settings).sign(data, expires_delta=expires_delta, now=now)
