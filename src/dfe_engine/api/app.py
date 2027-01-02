"""DFE Engine API -- FastAPI application factory.

Usage::

    from dfe_engine.api.app import create_app
    app = create_app()

Or via CLI::

    dfe-engine
"""

import contextlib
import functools
import sys
from collections.abc import AsyncGenerator, Callable, Generator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from scalo.api import install
from scalo.health import HealthManager, create_health_router
from scalo.logger import logger

from dfe_engine import __version__
from dfe_engine.api.conventions import HIERARCHY
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.fastapi_telemetry import FASTAPI_TELEMETRY
from dfe_engine.settings import DFESettings, e2e_routes_enabled, is_dev_posture, load_settings

if TYPE_CHECKING:
    from dfe_engine.feeds.rule_pass import Sources
    from dfe_engine.kafka.topics import TopicEnsureResult
    from dfe_engine.orgs.ingest_credentials import IngestCredential
    from dfe_engine.orgs.lifecycle import FinishedDeletes
    from dfe_engine.orgs.tenancy import Tenancy
    from dfe_engine.schema.phase import SchemaBootstrapState


def docs_served(settings: DFESettings) -> bool:
    """True when Swagger UI (/docs) and ReDoc (/redoc) are mounted.

    ``api.docs_enabled`` decides when set. Unset, only a dev posture serves them.
    """
    if settings.api.docs_enabled is not None:
        return settings.api.docs_enabled
    return is_dev_posture(settings.env)


def _until_first_pass(check: Callable[[], bool]) -> Callable[[], bool]:
    """A readiness check that stops calling *check* once it has passed."""
    passed = False

    def run() -> bool:
        nonlocal passed
        passed = passed or check()
        return passed

    return run


async def _watch_reachable(
    check: Callable[[], bool], report: Callable[[bool], None], interval_seconds: float
) -> None:
    """Report *check*'s answer every *interval_seconds*, off the loop and off the probe."""
    import asyncio

    while True:
        report(await asyncio.to_thread(check))
        await asyncio.sleep(interval_seconds)


async def _sweep_stranded_topics(
    registry: Any,
    settings: DFESettings,
    transforms: set[str] | None,
    *,
    in_turn: Callable[[Callable[[], None]], None],
) -> tuple[list[str], list[str]]:
    """Startup's pass over the stranded ``_load`` topics, off the event loop. Never raises.

    A topic a deploy left pending clears after a restart without waiting for a
    source write. Returns the topics removed and the ones still pending.
    """
    import asyncio

    from dfe_engine.api.v1.sources import sweep_stranded_topics
    from dfe_engine.appmgmt.derived import ENGINE_ACTOR

    # The turn is taken per source, so a broker that is down holds no write.
    removed, pending = await asyncio.to_thread(
        sweep_stranded_topics,
        registry,
        settings,
        transforms,
        actor=ENGINE_ACTOR,
        in_turn=in_turn,
    )
    if removed or pending:
        logger.info("stranded topics settled at startup", removed=removed, pending=pending)
    return removed, pending


async def _ensure_startup_topics(
    registry: Any | None,
    settings: DFESettings,
    credentials: Sequence[IngestCredential],
    *,
    turn: Callable[[], AbstractAsyncContextManager[None]],
) -> TopicEnsureResult:
    """Startup's ensure pass over every carried source's topics, off the event loop. Never raises.

    *credentials* bring the topic dfe-receiver keeps Windows hosts' positions in.

    Returns what the pass did. A fault in one half never hides what the other did.
    """
    import asyncio

    from dfe_engine.kafka.topics import (
        TopicEnsureResult,
        build_admin,
        deployment_topic_specs,
        ensure_topics,
        ensure_wec_bookmarks,
        source_replication_factor,
        topics_managed_at_startup,
    )
    from dfe_engine.source.registry import SourceNotFoundError, SourceUnreadableError

    async def carried_topics() -> TopicEnsureResult:
        done = TopicEnsureResult()
        if registry is None or not topics_managed_at_startup(settings):
            return done
        sources = await asyncio.to_thread(registry.get_all_sources)
        if not sources:
            return done
        # The broker is asked outside the write turn, so a dead one holds no write.
        admin = build_admin(settings=settings)
        factor = await asyncio.to_thread(source_replication_factor, settings, admin=admin)

        def specs_of(source: Any) -> list[Any]:
            specs = deployment_topic_specs(source, settings, replication_factor=factor)
            return [spec for spec in specs if spec.name]

        present: set[str] = set()
        ask = True
        for position, listed in enumerate(sources):
            if ask:
                try:
                    present = set(await asyncio.to_thread(admin.list_topic_names))
                except Exception as exc:
                    left = (spec.name for source in sources[position:] for spec in specs_of(source))
                    done.failed.extend((name, str(exc)) for name in dict.fromkeys(left))
                    return done
            ask = False
            names = [spec.name for spec in specs_of(listed)]
            done.existing.extend(name for name in names if name in present)
            if present.issuperset(names):
                continue
            # Read again in the turn, so a removed source's topics stay removed.
            async with turn():
                try:
                    current = await asyncio.to_thread(registry.get_source, listed.source)
                except SourceNotFoundError, SourceUnreadableError:
                    continue
                wanted = [spec for spec in specs_of(current) if spec.name not in present]
                if not wanted:
                    continue
                made = await asyncio.to_thread(
                    ensure_topics, wanted, admin=admin, settings=settings
                )
            done.created.extend(made.created)
            done.existing.extend(made.existing)
            done.failed.extend(made.failed)
            present.update(made.created, made.existing)
            ask = bool(made.failed)  # outside the turn, where a broker now gone ends the pass
        return done

    async def bookmark_topic() -> TopicEnsureResult:
        return await asyncio.to_thread(ensure_wec_bookmarks, credentials, settings)

    ensured = TopicEnsureResult()
    for ensure in (carried_topics, bookmark_topic):
        try:
            done = await ensure()
        except Exception as exc:  # a broker still coming up must never break startup
            logger.warning("kafka topics not ensured at startup", error=str(exc))
            continue
        ensured.created.extend(done.created)
        ensured.existing.extend(done.existing)
        ensured.failed.extend(done.failed)
    if ensured.created:
        logger.info("Kafka topics created at startup", topics=ensured.created)
    for name, error in ensured.failed:
        logger.warning("kafka topic not ensured at startup", topic=name, error=error)
    return ensured


def _log_rules_without_sources(source_registry: Any) -> None:
    """Log the stored rules that read no registered source. Never raises.

    A rule is saved against a registered source, so one stored before that is listed here
    for its author to save again. None is changed or dropped.
    """
    from dfe_engine.api.deps import get_rule_registry_optional
    from dfe_engine.hunts.rule_sources import log_unsourced_rules, source_check

    rules = get_rule_registry_optional()
    if rules is None or source_registry is None:
        return
    try:
        log_unsourced_rules(rules.list_rules(), source_check(source_registry))
    except Exception as exc:  # the listing is advisory and must never break startup
        logger.warning("stored rules not checked for sources at startup", error=str(exc))


def _build_org_registry(app: FastAPI, settings: DFESettings) -> None:
    """Build the org registry and where your org is named."""
    from dfe_engine.orgs.credential_lock import CredentialLock
    from dfe_engine.orgs.home import HomeOrgStore
    from dfe_engine.orgs.ingest_tokens import drop_token
    from dfe_engine.orgs.registry import OrgRegistry
    from dfe_engine.orgs.token_listeners import TokenListenerStore
    from dfe_engine.secrets import build_secrets

    config_dir = settings.config_dir
    config_root = Path(config_dir) if config_dir else Path("config")
    app.state.org_registry = OrgRegistry(
        config_root / "orgs", lock_timeout_seconds=settings.orgs.credential_lock_timeout_seconds
    )
    app.state.org_update_lock = CredentialLock(
        config_root / "orgs" / ".update.lock",
        timeout_seconds=settings.orgs.credential_lock_timeout_seconds,
        guards="the organisations",
    )
    # Ahead of the org seed, whose clean-up of an earlier org removes credentials.
    app.state.dfe_secrets = build_secrets(settings.secrets)
    app.state.org_registry.on_credential_removed(
        functools.partial(drop_token, app.state.dfe_secrets)
    )
    # Imported here: at module level the repository package imports this one.
    from dfe_engine.repository.clearer import SavedObjects

    app.state.saved_objects = SavedObjects(settings)
    app.state.org_registry.home = HomeOrgStore(
        config_dir=config_root, crud=getattr(app.state, "gitcrud", None)
    )
    app.state.org_registry.token_listeners = TokenListenerStore(
        config_dir=config_root, crud=getattr(app.state, "gitcrud", None), gitops=settings.gitops
    )


def _seed_orgs(app: FastAPI, settings: DFESettings, *, auth_dir: Path) -> None:
    """Read where your org is named, then seed the orgs the settings name."""
    from dfe_engine.api.deps import get_hunt_config_registry_optional
    from dfe_engine.auth.accounts import AccountStore
    from dfe_engine.auth.api_keys import APIKeyStore
    from dfe_engine.auth.attributes import AttributeStore
    from dfe_engine.auth.groups import GroupStore
    from dfe_engine.auth.oidc.registry import OIDCProviderRegistry
    from dfe_engine.gitops.repo import GitopsRemoteError
    from dfe_engine.orgs.bound_records import OrgStores
    from dfe_engine.orgs.seed import seed_orgs
    from dfe_engine.secrets import build_secrets

    # Read once so sessions of root accounts are bound to your org from the first request.
    try:
        app.state.org_registry.home_name()
    except (ValueError, GitopsRemoteError) as exc:
        logger.warning("your organisation not read at startup", error=str(exc))

    try:
        # The app's own stores are built after this step at start, so these read the same files.
        groups = GroupStore(auth_dir / "groups", admin_name=settings.auth.local.admin_name)
        groups.clear_saved = app.state.saved_objects
        accounts = AccountStore(auth_dir / "accounts")
        accounts.clear_saved = app.state.saved_objects
        stores = OrgStores(
            clear_saved=app.state.saved_objects,
            groups=groups,
            keys=APIKeyStore(auth_dir / "api-keys"),
            accounts=accounts,
            providers=OIDCProviderRegistry(auth_dir / "oidc-providers"),
            secrets=getattr(app.state, "dfe_secrets", None) or build_secrets(settings.secrets),
            deploy_repo=getattr(app.state, "gitcrud", None),
            group_attributes=AttributeStore(auth_dir / "sensitive-group-attributes"),
            account_attributes=AttributeStore(auth_dir / "sensitive-account-attributes"),
        )
        seed_orgs(
            stores=stores,
            registry=app.state.org_registry,
            seeds=settings.orgs.seed_orgs,
            hunts=get_hunt_config_registry_optional(),
        )
    except Exception as exc:  # a failed seed must never break startup
        logger.warning("organisations not seeded at startup", error=str(exc))


def _finish_deletes_in_the_background(app: FastAPI) -> None:
    """Finish each delete or dropped tenant id still marked, now and after every org write or account delete.

    A run that leaves one unfinished is run again with back-off, so a delete made while
    ClickHouse is down is finished once it answers.
    """
    import asyncio

    from dfe_engine.api.v1.oidc_providers import refresh_relying_party
    from dfe_engine.governance.ch import ReconcileMetrics, ReconcileTrigger

    loop = asyncio.get_running_loop()

    def finish() -> FinishedDeletes:
        removed: list[str] = []
        finished = app.state.org_lifecycle.finish_marked_deletes(removed=removed)
        if removed:
            # A deleted provider must stop serving sign-ins now, not at restart.
            asyncio.run_coroutine_threadsafe(refresh_relying_party(app), loop)
        return finished

    trigger = ReconcileTrigger(
        finish, metrics=ReconcileMetrics(app.state.metrics_manager), reconcile="saved_objects"
    )
    app.state.saved_objects_reconcile = trigger
    app.state.org_registry.on_change(trigger.request)
    app.state.account_store.on_delete_marked = trigger.request
    trigger.request()


def _run_feeds_in_the_background(app: FastAPI, settings: DFESettings) -> None:
    """Fetch each rule feed when it falls due, and keep the generated rules up to date."""
    import asyncio
    from datetime import UTC, datetime

    from dfe_engine.api.deps import (
        get_clickhouse_client,
        get_field_map_registry_optional,
    )
    from dfe_engine.feeds.fetch import FetchDeps
    from dfe_engine.feeds.lease import clickhouse_lease
    from dfe_engine.feeds.rule_pass import PassDeps, PassState, RulePass
    from dfe_engine.feeds.runner_trials import RunnerTrials
    from dfe_engine.feeds.schedule import FeedFetcher
    from dfe_engine.gitcrud.routing import WritePosture
    from dfe_engine.governance.ch import ReconcileMetrics, ReconcileTrigger
    from dfe_engine.governance.ch.trigger import request_every
    from dfe_engine.hunts.org_fence import rule_client
    from dfe_engine.sigma.feed_type import SIGMA, SigmaFeedType

    work_dir = Path(settings.config_dir or "config") / ".feed-cache"

    def lease(name: str) -> Any:
        return clickhouse_lease(
            get_clickhouse_client(settings),
            data_database=settings.clickhouse.effective_data_database,
            name=name,
            seconds=settings.feeds.lease_seconds,
        )

    def posture() -> WritePosture:
        return WritePosture.from_settings(
            app.state.settings, forge=getattr(app.state, "forge", None)
        )

    def fetch_deps() -> FetchDeps:
        return FetchDeps(
            crud=app.state.gitcrud,
            posture=posture(),
            settings=app.state.settings,
            types=getattr(app.state, "feed_types", {}),
            secrets=app.state.dfe_secrets,
            work_dir=work_dir,
            lease=lease,
        )

    def pass_deps() -> PassDeps:
        return PassDeps(
            crud=app.state.gitcrud,
            posture=posture(),
            types=getattr(app.state, "feed_types", {}),
            trials=app.state.rule_trials,
            sources=functools.partial(_feed_sources, app.state.settings),
            orgs=functools.partial(_feed_orgs, app.state.org_registry),
            follow=functools.partial(_follow_feed_hunts, app),
            lease=lease,
            cron=app.state.settings.feeds.hunt_cron,
            today=lambda: datetime.now(UTC).date(),
            read_wait_seconds=app.state.settings.feeds.read_wait_seconds,
            count_wait_seconds=app.state.settings.feeds.count_wait_seconds,
        )

    app.state.feed_types = {
        SIGMA: SigmaFeedType(
            field_maps=get_field_map_registry_optional,
            default_standard=lambda: app.state.settings.fieldmap.default_standard,
        )
    }
    app.state.rule_trials = RunnerTrials(
        lambda: rule_client(app.state.settings),
        lambda: app.state.settings.feeds,
        lookup_databases=lambda: app.state.settings.hunts.lookup_databases,
    )
    app.state.rule_pass = RulePass(pass_deps, follow_seconds=settings.feeds.pass_seconds)

    class Run:
        def __init__(self, errors: list[str]) -> None:
            self.errors = errors

    def run_pass() -> Run:
        found = app.state.rule_pass.run()
        return Run([found.detail] if found.state is PassState.STOPPED else [])

    app.state.rule_feeds_pass = ReconcileTrigger(
        run_pass, metrics=ReconcileMetrics(app.state.metrics_manager), reconcile="feeds"
    )
    app.state.rule_feeds_ticker = asyncio.create_task(
        request_every(app.state.rule_feeds_pass, settings.feeds.pass_seconds),
        name="rule-feeds-pass",
    )
    app.state.org_registry.on_change(app.state.rule_feeds_pass.request)

    def field_maps_changed() -> None:
        # A map changes how rules bind with no change on main.
        app.state.rule_pass.forget()
        app.state.rule_feeds_pass.request()

    if (field_maps := get_field_map_registry_optional()) is not None:
        field_maps.on_change(field_maps_changed)
    app.state.feed_fetcher = FeedFetcher(
        fetch_deps,
        retry_seconds=settings.feeds.retry_seconds,
        on_commit=app.state.rule_feeds_pass.request,
    )
    app.state.feed_fetch = asyncio.create_task(
        app.state.feed_fetcher.run_forever(settings.feeds.tick_seconds), name="feed-fetch"
    )


def _feed_sources(settings: DFESettings) -> Sources:
    """Every source a generated rule can read, and why each other one can't be read by one.

    Raises:
        PassStoppedError: A source can't be read.
    """
    from dfe_engine.api.deps import get_source_registry_optional
    from dfe_engine.feeds.rule_pass import PassStoppedError, Sources
    from dfe_engine.feeds.types import SourceView
    from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2, source_column_types

    registry = get_source_registry_optional()
    if registry is None:
        raise PassStoppedError("there is no source registry")
    found, unbuilt, left_out = {}, {}, {}
    for name in registry.stored_names():
        try:
            source = registry.get_source(name)
        except Exception as exc:  # whatever it raises, no rule is judged without the source
            raise PassStoppedError(f"source {name} can't be read: {type(exc).__name__}") from exc
        if not source.enabled:
            left_out[source.source] = "it is disabled"
            continue
        if not source.owns_landing_topic:
            left_out[source.source] = (
                "its events land in a shared topic, so it has no table of its own"
            )
            continue
        try:
            snap = source.versions[source.runtime_version_id()]
            if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
                unbuilt[source.source] = "it has no schema, so no rule can read it"
                continue
            columns = source_column_types(source, settings=settings)
        except Exception as exc:  # one source's broken schema holds back that source alone
            unbuilt[source.source] = f"its table can't be worked out: {type(exc).__name__}: {exc}"
            continue
        found[source.source] = SourceView(
            name=source.source,
            database=settings.clickhouse.effective_data_database,
            table=source.table_name,
            columns=frozenset(columns),
            definition=source.to_yaml_dict(),
            column_types=dict(columns),
        )
    return Sources(found, unbuilt, left_out)


def _feed_orgs(registry: Any) -> dict[str, tuple[str, ...]]:
    """Each org's tenant ids. Only an org with no record is gone.

    Raises:
        PassStoppedError: An org file can't be read.
    """
    from dfe_engine.feeds.rule_pass import PassStoppedError
    from dfe_engine.orgs.tenant_scope import org_tenant_ids

    orgs, unreadable = registry.snapshot()
    if unreadable:
        raise PassStoppedError(f"fix orgs/{', orgs/'.join(sorted(unreadable))} first")
    return {org.name: tuple(org_tenant_ids(org)) for org in orgs}


def _follow_feed_hunts(app: FastAPI, names: list[str]) -> None:
    from dfe_engine.api.pack_content import follow_hunts

    for line in follow_hunts(app.state.gitcrud, app.state.settings, names):
        logger.warning("Generated hunt not followed through", reason=line)


def _seed_deploy_repo(gitcrud: Any, settings: DFESettings) -> None:
    """Give the deploy repo what it starts with: the mounted library and the default apps."""
    from dfe_engine.appmgmt import seed, seed_instances

    try:
        for line in seed.seed_library(gitcrud, seed.seed_dir()):
            logger.info("Seeded the library from mounted content", change=line)
    except Exception as exc:  # the library is still usable without shipped content
        logger.warning("library not seeded from mounted content", error=str(exc))

    # An app instance IS its values overlay, so a deploy repo carrying none
    # deploys nothing and the reconcile has nothing to compile onto.
    try:
        for service in seed_instances.seed_default_instances(gitcrud, settings):
            logger.info("Seeded a default app instance", app=service)
    except Exception as exc:  # the deploy repo is seeded again on the next start
        logger.warning("default app instances not seeded at startup", error=str(exc))


def _compile_deploy_repo(
    app: FastAPI, settings: DFESettings, gitcrud: Any, source_registry: Any
) -> tuple[bool, set[str] | None]:
    """Compile the sources and profiles into the deploy repo's apps, and render their config.

    Returns:
        Whether the apps were reconciled, and the transforms deployed when they were.
    """
    from dfe_engine.api.v1.sources import table_made, transform_instances
    from dfe_engine.appmgmt import appconfig, derived
    from dfe_engine.ingest.store import IngestStore
    from dfe_engine.orgs.tenancy import Tenancy

    reconciled, transforms = False, None
    # Ahead of the reconcile, which compiles the profiles a source binds.
    try:
        for profile in IngestStore(gitcrud).seed_core_profiles():
            logger.info("Seeded a compatibility profile from dfe-schemas", profile=profile)
    except (
        Exception
    ) as exc:  # seeded again on the next start, a source binding it refused till then
        logger.warning("compatibility profiles not seeded at startup", error=str(exc))
    # Behind a remote that doesn't answer, this clone may hold less than main does.
    current = gitcrud.repo.follow_remote()
    if source_registry is not None and current:
        try:
            transforms = transform_instances(gitcrud)
            tenancy = Tenancy.read(app.state.org_registry)
            for line in derived.reconcile(
                gitcrud,
                source_registry,
                settings,
                tenancy=tenancy,
                has_table=functools.partial(table_made, settings),
            ):
                logger.info("Reconciled app overlay with the sources", change=line)
            reconciled = True
        except Exception as exc:  # the apps are still reconciled on the next source write
            logger.warning("apps not reconciled with the sources at startup", error=str(exc))

    # Where no chart renders the overlay into the app's own config file, the
    # engine does it -- and it must happen before the containers that mount the
    # result are gated on this one becoming healthy.
    for hint in appconfig.render_and_report(gitcrud, settings, prune=current):
        logger.info("An app's rendered config needs its container restarted", hint=hint)
    return reconciled, transforms


@dataclass(frozen=True, slots=True)
class _StoredContent:
    """What start-up made of the stored content.

    Attributes:
        stores: The account, group, API key and role stores, and the role config.
        reconciled: Whether the deploy repo's apps were reconciled with the sources.
        transforms: The transforms deployed, when they were.
    """

    stores: tuple[Any, ...]
    reconciled: bool
    transforms: set[str] | None


@contextlib.contextmanager
def _named_step(name: str) -> Generator[None]:
    """Name the step on whatever it raises, so a failed attach says which one."""
    try:
        yield
    except Exception as exc:
        exc.add_note(f"{name}:")
        raise


def _check_local_admin(crud: Any, settings: DFESettings, *, accounts_dir: Path | None) -> None:
    """Refuse the shipped admin password outside a dev posture, unless the admin is retired.

    Args:
        crud: The deploy repo, or None when it isn't cloned or gitops is off.
        settings: The engine's settings.
        accounts_dir: The live accounts while the deploy repo can't say whether the admin is
            retired. With no enabled admin there, the check waits.

    Raises:
        DefaultCredentialsError: No admin password was minted.
    """
    from dfe_engine.auth import admin_retirement
    from dfe_engine.auth.accounts import AccountFileError, AccountStore
    from dfe_engine.auth.bootstrap import admin_account_name, require_admin_password

    local = settings.auth.local
    if accounts_dir is None:
        retired = admin_retirement.is_retired(crud)
    else:
        try:
            admin = AccountStore(accounts_dir).get(admin_account_name(local.admin_name))
        except AccountFileError:
            admin = None
        retired = admin is None or not admin.enabled
    require_admin_password(local.admin_password, settings.env, retired=retired)


def _start_from_stored_content(
    app: FastAPI,
    settings: DFESettings,
    crud: Any,
    *,
    accounts: Callable[..., tuple[Any, ...]],
    auth_dir: Path,
    seed_core: Callable[..., None],
    tables_converged: bool,
    source_registry: Any,
) -> _StoredContent:
    """Run what start-up does with the deploy repo and the stores read from it.

    Start calls this when the repo is there and the attach when it arrives, so the two
    cannot differ. With *crud* None only what needs no deploy repo runs.
    """
    from dfe_engine.auth import admin_retirement
    from dfe_engine.orgs.role_groups import ensure_org_role_groups

    awaiting_repo = crud is None and app.state.gitcrud is not None
    with _named_step("local admin"):
        admin_held = awaiting_repo or admin_retirement.sign_in_held(crud)
        live = auth_dir / "accounts" if admin_held else None
        _check_local_admin(crud, settings, accounts_dir=live)
    if admin_held:
        until = "is cloned" if awaiting_repo else "has auth settings that load"
        logger.warning(f"The local admin can't sign in until the deploy repo {until}")
    if crud is not None:
        from dfe_engine.gitcrud.factory import seed_governance
        from dfe_engine.gitops.support_drift import log_support_drift

        with _named_step("governance settings"):
            seed_governance(crud.repo)
        # SUPPORT-DRIFT: name every component the deploy repo's pins.yaml moves
        # off the certified stack (untested combination, operator-owned risk).
        try:
            log_support_drift(crud.repo_path)
        except Exception as exc:  # the notice must never break startup
            logger.warning("SUPPORT-DRIFT check unavailable", error=str(exc))

    seed_core(tables_bootstrapped=tables_converged)
    # Ahead of the reconcile below because a source's overlay may link a shipped
    # artefact, which has to exist before the link resolves.
    if crud is not None:
        _seed_deploy_repo(crud, settings)
    # Ahead of the reconcile below, which compiles the orgs into the apps' tenancy,
    # and of the CH RBAC reconcile, so a seeded org is fenced on this boot.
    with _named_step("organisations"):
        _seed_orgs(app, settings, auth_dir=auth_dir)
    _log_rules_without_sources(source_registry)

    # The deploy repo's derived app state follows the sources, and a fresh deploy
    # seeds its apps with none: compile it in now, or the receiver has no
    # destination until somebody writes a source.
    reconciled, transforms = False, None
    if crud is not None:
        with _named_step("apps"):
            reconciled, transforms = _compile_deploy_repo(app, settings, crud, source_registry)

    with _named_step("accounts"):
        stores = accounts(gitcrud=crud, admin_held=admin_held, clear_saved=app.state.saved_objects)
    # Seeded orgs skip the lifecycle, so every org's admin and viewer groups are made here.
    group_store = stores[1]
    with _named_step("org role groups"):
        for org in app.state.org_registry.list():
            try:
                ensure_org_role_groups(group_store=group_store, org=org.name)
            except (
                OSError,
                SavedObjectsLeftError,
                ValueError,
            ) as exc:  # a missing group must never break startup
                logger.warning("org role groups not created", org=org.name, error=str(exc))

    if crud is not None:
        from dfe_engine.gitcrud.auto_merge import resolve_state, startup_banner

        with _named_step("auto-merge"):
            startup_banner(resolve_state(crud, environment=settings.env, mode=settings.gitops.mode))
    return _StoredContent(stores=stores, reconciled=reconciled, transforms=transforms)


def _keep_bearer_tokens_in_step(app: FastAPI) -> None:
    """Rewrite the receiver's bearer secrets now, and after every org or credential write.

    Every writer goes through the org registry, so a credential removed by any of
    them stops working. A secrets backend or mirror
    Secret that is down never breaks startup or a write: the next change, or the next
    boot, rewrites the bearer secrets.
    """
    from dfe_engine.orgs.ingest_tokens import sync_bearer_tokens

    registry = app.state.org_registry
    secrets = app.state.dfe_secrets
    mirror = app.state.bearer_mirror

    def sync() -> None:
        sync_bearer_tokens(registry, secrets, mirror)

    def sync_or_log() -> None:
        try:
            sync()
        except Exception as exc:  # the secrets backend may come up after the engine
            logger.warning("receiver bearer tokens not rewritten at startup", error=str(exc))

    sync_or_log()
    # Run again once a deploy repo that was away at the start is there to read.
    app.state.sync_bearer_tokens = sync_or_log

    def revoke(change: Callable[[Tenancy], Tenancy]) -> None:
        mirrored = getattr(app.state, "bearer_mirror", None)
        sync_bearer_tokens(registry, secrets, mirrored, change=change)

    registry.on_change(sync)
    registry.on_revoke(revoke)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Application lifespan: bootstrap registries on startup, cleanup on shutdown."""
    import asyncio

    from dfe_engine.schema.phase import STATE_UNKNOWN

    settings: DFESettings = app.state.settings
    health: HealthManager = app.state.health_manager

    sys.setswitchinterval(settings.api.thread_switch_seconds)

    from dfe_engine.bootstrap import ensure_storage

    ensure_storage(settings=settings)

    # Refused here: a misspelt default would otherwise build no view and say nothing.
    from dfe_engine.fieldmap.registry import require_known_default_standard

    require_known_default_standard(
        settings.fieldmap.default_standard, settings.fieldmap.fieldmaps_dir
    )

    # Fire-and-forget startup version check. On by default, any
    # version_check.* cascade key overrides (enabled: false kills it).
    # Must never break startup.
    try:
        from scalo.version_check import check_on_startup

        from dfe_engine.stack_version_check import ENGINE_PRODUCT, engine_check_config

        check_on_startup(
            product=ENGINE_PRODUCT,
            version=__version__,
            config=engine_check_config(),
        )
    except Exception as exc:
        logger.debug("version check unavailable", error=str(exc))

    from dfe_engine.api.deps import bootstrap_registries, shutdown_registries

    # None only with gitops off: a failed build stops the start rather than fall back.
    from dfe_engine.gitcrud.factory import build_gitcrud

    gitcrud = build_gitcrud(
        settings.gitops, app.state.metrics_manager, tls=settings.outbound_tls("forge")
    )
    app.state.gitcrud = gitcrud
    # A repo that could not be cloned answers 503 until it is, so startup leaves it
    # alone and takes it up once cloned. Every registry is still bound to it.
    attached = gitcrud is not None and gitcrud.repo.attached
    cloned = gitcrud if attached else None
    from dfe_engine.appmgmt import appconfig

    # The deploy repo's own write check judges an overlay by this deployment.
    appconfig.judge_writes_by(lambda: app.state.settings)

    # Forge client for opening review PRs when a production+team write may not
    # commit straight to main (gitcrud/routing.py). None -> that posture refuses.
    # Ahead of the registries: the hunt and rule ones write through that path.
    try:
        from dfe_engine.gitcrud.forge import build_forge

        app.state.forge = (
            build_forge(settings.gitops, settings.outbound_tls("forge"))
            if gitcrud is not None
            else None
        )
    except Exception as exc:  # never let forge setup break app startup
        logger.warning("gitops review-PR forge unavailable", error=str(exc))
        app.state.forge = None

    bootstrap_registries(settings, gitcrud=gitcrud, forge=app.state.forge)

    from dfe_engine.api.deps import get_source_registry_optional
    from dfe_engine.clickhouse.bootstrap import bootstrap_clickhouse
    from dfe_engine.gitcrud.retention import effective_settings

    source_registry = get_source_registry_optional()

    def current_settings() -> DFESettings:
        # Read at each use, so the console's table defaults apply once the repo is there.
        crud = app.state.gitcrud
        there = crud is not None and crud.repo.attached
        return effective_settings(settings, crud if there else None)

    # One loop brings every table that follows the default TTL to the committed value:
    # after the schema pass below, and after every change of the default. It reads the
    # deploy repo and the registry when a pass runs, so neither is fixed at this point.
    from dfe_engine.api.deps import get_clickhouse_client
    from dfe_engine.governance.ch import ReconcileMetrics, ReconcileTrigger
    from dfe_engine.schema.retention import (
        CONVERGE_ATTRIBUTE,
        ConvergePass,
        converge_default_ttl,
        request_converge,
    )

    def converge_retention_now() -> ConvergePass:
        registry = get_source_registry_optional()
        return converge_default_ttl(
            get_clickhouse_client(settings),
            settings=settings,
            crud=app.state.gitcrud,
            load_sources=registry.get_all_sources if registry is not None else tuple,
        )

    setattr(
        app.state,
        CONVERGE_ATTRIBUTE,
        ReconcileTrigger(
            converge_retention_now,
            metrics=ReconcileMetrics(app.state.metrics_manager),
            reconcile="retention",
        ),
    )

    # Each pass reads the registry when it runs, so a retried pass sees later deploys and an unreadable registry fails only the source passes, never the boot.
    # Without a registry no source write ever rebuilds all_sources, so boot builds it over the landing table alone (`tuple` loads no sources).
    def run_schema_pass() -> SchemaBootstrapState:
        return bootstrap_clickhouse(
            load_sources=source_registry.get_all_sources if source_registry is not None else tuple,
            metrics=app.state.schema_metrics,
            settings=current_settings(),
        )

    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager

    # Ahead of the first ClickHouse call, so the wait for a server that is down is counted.
    ClickHouseManager.metrics = app.state.metrics_manager
    schema_state = run_schema_pass()
    tables_bootstrapped = schema_state.converged
    if tables_bootstrapped:
        request_converge(app.state)

    from dfe_engine.api.deps import get_field_map_registry_optional
    from dfe_engine.api.write_turn import turn_for_app, write_turn_from_thread
    from dfe_engine.source.view_converge import (
        CONVERGE_ATTRIBUTE as VIEW_CONVERGE,
    )
    from dfe_engine.source.view_converge import converge_source_views, request_view_converge

    in_source_turn = write_turn_from_thread(app, asyncio.get_running_loop())

    def converge_views_now():
        # The start-up settings: the console's table defaults change no view, and reading them
        # here would read the deploy repo outside the write turn.
        return converge_source_views(
            get_clickhouse_client(settings),
            settings=settings,
            registry=get_source_registry_optional(),
            field_maps=get_field_map_registry_optional(),
            in_turn=in_source_turn,
        )

    setattr(
        app.state,
        VIEW_CONVERGE,
        ReconcileTrigger(
            converge_views_now,
            metrics=ReconcileMetrics(app.state.metrics_manager),
            reconcile="source_views",
        ),
    )
    if (field_maps := get_field_map_registry_optional()) is not None:
        # A map edited as a file or synced in changes views as an API write does.
        field_maps.on_change(functools.partial(request_view_converge, app.state))

    # After the bootstrap, which is what makes the landing table exist: the seed records the source as deployed, and that must not be claimed before it is true.
    from dfe_engine.source.core_sources import seed_core_sources

    def seed_core(*, tables_bootstrapped: bool) -> None:
        if source_registry is None:
            return
        try:
            seed_core_sources(
                registry=source_registry,
                settings=current_settings(),
                tables_bootstrapped=tables_bootstrapped,
            )
        except Exception as exc:  # a failed seed must never break startup
            logger.warning("core sources not seeded", error=str(exc))

    def retry_schema_pass() -> None:
        from dfe_engine.clickhouse.bootstrap import SchemaRetry
        from dfe_engine.governance.ch import TRIGGER_ATTRIBUTES

        def schema_converged() -> None:
            seed_core(tables_bootstrapped=True)
            request_converge(app.state)
            request_view_converge(app.state)
            # The pass re-applied the dfe-schemas roles over the engine's budgets, and a
            # reconcile that got through before it found no projection tables to fill.
            # The table holding saved objects may only now be there.
            for name in (*TRIGGER_ATTRIBUTES, "saved_objects_reconcile"):
                trigger = getattr(app.state, name, None)
                if trigger is not None:
                    trigger.request()

        app.state.schema_retry = SchemaRetry(
            run_schema_pass,
            resilience=settings.clickhouse.resilience,
            on_converged=schema_converged,
        )
        app.state.schema_retry.start()

    if schema_state.transient:
        retry_schema_pass()

    # A rule may read a lookup database, so one holding an org's rows stops the start here.
    from dfe_engine.governance.ch import ch_admin_client
    from dfe_engine.hunts.lookups import refuse_tenant_lookups_if_reachable

    refuse_tenant_lookups_if_reachable(
        functools.partial(ch_admin_client, settings), settings.hunts.lookup_databases
    )

    # Every carried source's topics, at boot rather than at its next deploy: a
    # deployment restored from its config repo otherwise has topics only for the
    # sources somebody happens to redeploy, and the rest produce into nothing.
    from dfe_engine.kafka.topics import topics_managed_at_startup
    from dfe_engine.orgs.wec import wec_rows

    async def ensure_topics() -> None:
        carried: list[Any] = []
        if source_registry is not None and topics_managed_at_startup(settings):
            try:
                carried = await asyncio.to_thread(source_registry.get_all_sources)
            except Exception as exc:  # an unreadable registry must never break startup
                logger.warning("kafka topics not ensured at startup", error=str(exc))
        credentials: list[IngestCredential] = []
        try:
            credentials = await asyncio.to_thread(app.state.org_registry.ingest_credentials.list)
        except OSError as exc:  # the sources' topics don't need them
            logger.warning("ingest credentials not listed at startup", error=str(exc))
        if not carried and not wec_rows(credentials):
            return
        # Not awaited: nothing is served until startup returns, and each broker call can stall.
        app.state.startup_topic_ensure = asyncio.create_task(
            _ensure_startup_topics(
                source_registry if carried else None,
                settings,
                credentials,
                turn=turn_for_app(app),
            ),
            name="startup-topic-ensure",
        )

    _build_org_registry(app, settings)

    from dfe_engine.orgs.tenancy import Tenancy
    from dfe_engine.source.registry import read_tenancy_from

    # A source save checks a fetched source's org against the one shared fetcher.
    read_tenancy_from(
        functools.partial(Tenancy.read, app.state.org_registry),
        hold=app.state.org_registry.bearer_lock,
    )

    def sweep_topics(transforms: set[str] | None) -> None:
        # Not awaited: nothing is served until startup returns, and each broker call can stall.
        app.state.stranded_topic_sweep = asyncio.create_task(
            _sweep_stranded_topics(source_registry, settings, transforms, in_turn=in_source_turn),
            name="stranded-topic-sweep",
        )

    # Bootstrap auth stores
    from dfe_engine.auth.bootstrap import bootstrap_auth
    from dfe_engine.auth.local_provider import LocalAuthProvider

    auth_dir_str = settings.auth.auth_dir
    if not auth_dir_str:
        config_dir = settings.config_dir
        if config_dir:
            auth_dir_str = str(Path(config_dir) / "auth")
        else:
            # Fallback to a temp-safe default under cwd
            auth_dir_str = str(Path("config") / "auth")

    auth_dir = Path(auth_dir_str)

    from dfe_engine.auth.groups import GroupMetrics

    group_metrics = GroupMetrics(app.state.metrics_manager)

    from dfe_engine.auth.bootstrap import require_hashable_passwords

    require_hashable_passwords(
        settings.auth.local.admin_password, settings.auth.local.seed_accounts
    )

    accounts = functools.partial(
        bootstrap_auth,
        auth_dir,
        default_admin_password=settings.auth.local.admin_password,
        default_admin_name=settings.auth.local.admin_name,
        admin_password_managed=settings.auth.local.admin_password_managed,
        group_metrics=group_metrics,
        seed_accounts=settings.auth.local.seed_accounts,
        breakglass_password=settings.auth.local.breakglass_password,
        recovery_email=settings.auth.local.recovery_email,
    )
    start_from_stored_content = functools.partial(
        _start_from_stored_content,
        app,
        settings,
        accounts=accounts,
        auth_dir=auth_dir,
        seed_core=seed_core,
        source_registry=source_registry,
    )
    stored = start_from_stored_content(cloned, tables_converged=tables_bootstrapped)
    # In the background, after the sources and their deploy records can be read. With
    # the bootstrap switched off the state is unknown, and the pass skips absent tables.
    if tables_bootstrapped or schema_state.state == STATE_UNKNOWN:
        request_view_converge(app.state)
    await ensure_topics()
    if stored.reconciled:
        sweep_topics(stored.transforms)
    account_store, group_store, api_key_store, role_store, role_config = stored.stores
    app.state.account_store = account_store
    app.state.group_store = group_store
    app.state.api_key_store = api_key_store
    app.state.role_store = role_store
    app.state.role_config = role_config
    app.state.auth_provider = LocalAuthProvider(account_store, group_store)

    # Sensitive-attribute stores: a SEPARATE keyed store per entity kind, never
    # inline on the account/group model (a broad read would leak them).
    from dfe_engine.auth.attributes import AttributeStore

    app.state.account_sensitive_attributes = AttributeStore(
        auth_dir / "sensitive-account-attributes"
    )
    app.state.group_sensitive_attributes = AttributeStore(auth_dir / "sensitive-group-attributes")

    from dfe_engine.secrets import build_secret_mirror, warn_on_aws_managed_key

    # Ahead of the first store use, so a failed mint cannot hide which key it ran under.
    warn_on_aws_managed_key(settings.secrets)

    # JWT authority: the engine as the single ES384 issuer - signs, verifies, and
    # publishes the JWKS. Shares its scalo.secrets signing key with create_access_token.
    from dfe_engine.api.deps import jwt_authority_for

    app.state.jwt_authority = jwt_authority_for(settings)

    # The one entry point for secrets the engine mints - OIDC provider credentials and
    # rule feed tokens resolve through it, never through a backend SDK.
    app.state.bearer_mirror = build_secret_mirror(
        settings.ingest.bearer_secret, settings.outbound_tls("kubernetes").exception
    )
    _keep_bearer_tokens_in_step(app)

    from dfe_engine.governance import PolicyStore

    app.state.policy_store = PolicyStore(gitcrud) if gitcrud is not None else None

    # Bootstrap OIDC provider registry
    from dfe_engine.auth.oidc.registry import OIDCProviderRegistry, ProviderMetrics

    oidc_dir = auth_dir / "oidc-providers"
    oidc_dir.mkdir(parents=True, exist_ok=True)
    app.state.oidc_provider_registry = OIDCProviderRegistry(
        oidc_dir, metrics=ProviderMetrics(app.state.metrics_manager)
    )

    # Build the OIDC relying party from the enabled providers. The engine is the
    # RP + single token issuer: it terminates the IdP login and re-mints its own
    # ES384 token. Zero providers is fine (an empty registry -> every login 404s).
    # This is only the INITIAL build - the RP is rebuilt whenever the provider
    # registry changes, so a new provider can serve logins without a restart.
    from dfe_engine.auth.oidc.rp import build_relying_party

    app.state.oidc_rp = build_relying_party(
        app.state.oidc_provider_registry,
        secrets=app.state.dfe_secrets,
        metrics=app.state.oidc_login_metrics,
        directory_deadline_seconds=settings.auth.oidc_login_directory_deadline_seconds,
        tls=settings.outbound_tls("oidc"),
    )

    # Bootstrap HyperDX client (optional)
    if settings.hyperdx.enabled and settings.hyperdx.base_url:
        from dfe_engine.auth.jwt_authority import HYPERDX_AUDIENCE, MachineTokenSource
        from dfe_engine.hyperdx.client import HyperDXClient

        # Engine-signed machine JWTs replace the stored api key (dfe-engine#149).
        token_source = MachineTokenSource(app.state.jwt_authority, audience=HYPERDX_AUDIENCE)
        app.state.hyperdx_client = HyperDXClient(
            base_url=settings.hyperdx.base_url,
            token_provider=token_source.token,
            tls=settings.outbound_tls("hyperdx"),
            ca_cert=settings.hyperdx.ca_cert,
        )
        logger.info("HyperDX client initialized", base_url=settings.hyperdx.base_url)

        # In the background, because HyperDX may boot after the engine and startup must not wait on it.
        from dfe_engine.hyperdx.engine_sources import (
            EngineSourcesRegistration,
            load_deployed_sources,
        )

        registration = EngineSourcesRegistration(
            client=app.state.hyperdx_client,
            database=settings.clickhouse.effective_data_database,
            deployed_sources=functools.partial(
                load_deployed_sources, registry=source_registry, settings=settings
            )
            if source_registry is not None
            else tuple,
            stored_names=source_registry.stored_names if source_registry is not None else tuple,
        )
        registration.start()
        app.state.engine_sources_registration = registration

    # Reconciles the seeded quota tiers + service roles + per-org roles/row
    # policies on _org_id into ClickHouse, plus one CH user per RBAC group
    # holding that group's org role. On by default: these policies ARE the tenant
    # fence, so a deployment that skipped them would carry _org_id on every row
    # and enforce none of it. Never fatal and never a readiness gate: a failed run
    # retries in the background until it gets through, and every org or group
    # change runs it again, so neither a late ClickHouse nor a new org needs a restart.
    from dfe_engine.governance.ch import (
        ReconcileMetrics,
        ReconcileResult,
        ReconcileTrigger,
        ch_admin_client,
        tenant_isolation_enabled,
    )

    if tenant_isolation_enabled():
        from dfe_engine.governance.ch import (
            note_ch_projection,
            reconcile_from_stores,
            request_ch_rbac_reconcile,
        )
        from dfe_engine.governance.ch.trigger import RBAC_PASS_SECONDS, request_every

        def reconcile_ch_rbac_now() -> ReconcileResult:
            result = reconcile_from_stores(
                ch_admin_client(settings),
                settings=settings,
                org_registry=app.state.org_registry,
                group_store=app.state.group_store,
                role_config=app.state.role_config,
            )
            note_ch_projection(app.state, result)
            return result

        app.state.ch_rbac_reconcile = ReconcileTrigger(
            reconcile_ch_rbac_now, metrics=ReconcileMetrics(app.state.metrics_manager)
        )
        if app.state.ch_rbac_reconcile.run_now():
            logger.info("CH RBAC reconcile complete")
        # Wired after the startup run, which already covers the orgs seeded above.
        app.state.org_registry.on_change(lambda: request_ch_rbac_reconcile(app.state))
        app.state.ch_rbac_ticker = asyncio.create_task(
            request_every(app.state.ch_rbac_reconcile, RBAC_PASS_SECONDS, now=False),
            name="ch-rbac-ticker",
        )
    else:
        # The service users are the workers' least privilege, not the tenant fence,
        # so the hunt runner and the view reader get theirs with isolation off too.
        from dfe_engine.governance.ch import reconcile_service_roles_from_settings

        def reconcile_service_roles_now() -> ReconcileResult:
            return reconcile_service_roles_from_settings(
                ch_admin_client(settings), settings=settings
            )

        app.state.ch_service_role_reconcile = ReconcileTrigger(
            reconcile_service_roles_now,
            metrics=ReconcileMetrics(app.state.metrics_manager),
            reconcile="service_roles",
        )
        if app.state.ch_service_role_reconcile.run_now():
            logger.info("CH service-role reconcile complete")

    # Bootstrap org lifecycle manager
    from dfe_engine.api.v1.oidc_providers import refresh_relying_party
    from dfe_engine.orgs.bound_records import OrgStores
    from dfe_engine.orgs.lifecycle import OrgLifecycleManager

    hdx_client = getattr(app.state, "hyperdx_client", None)
    app.state.org_lifecycle = OrgLifecycleManager(
        registry=app.state.org_registry,
        hyperdx_client=hdx_client,
        stores=OrgStores(
            groups=app.state.group_store,
            keys=app.state.api_key_store,
            accounts=app.state.account_store,
            providers=app.state.oidc_provider_registry,
            secrets=app.state.dfe_secrets,
            registry=app.state.org_registry,
            clear_saved=app.state.saved_objects,
            deploy_repo=app.state.gitcrud,
            group_attributes=app.state.group_sensitive_attributes,
            account_attributes=app.state.account_sensitive_attributes,
        ),
        on_providers_removed=functools.partial(refresh_relying_party, app),
    )
    _finish_deletes_in_the_background(app)
    # Bootstrap JIT provisioner
    from dfe_engine.auth.jit import JitProvisioner

    app.state.jit_provisioner = JitProvisioner(
        account_store=account_store,
        group_store=group_store,
        hyperdx_client=getattr(app.state, "hyperdx_client", None),
        # The same override the bootstrap seeds the admin with, so a renamed
        # admin stays out of an IdP's reach.
        admin_name=settings.auth.local.admin_name,
        source_provider_bindings=settings.auth.source_provider_bindings,
        home_org=app.state.org_registry.home_name_known,
        provider_registry=app.state.oidc_provider_registry,
    )

    # Bootstrap task manager for async background tasks
    from dfe_engine.api.task_manager import TaskManager

    app.state.task_manager = TaskManager(max_active=settings.api.max_active_tasks)

    # Sampler singleton (holds the shared logreducer concurrency gate)
    from dfe_engine.sampling import Sampler

    app.state.sampler = Sampler(
        settings.sampler,
        settings.kafka,
        settings.clickhouse,
        settings.outbound_tls("kafka").exception,
    )

    # Synthetic data service (synthetic reference streams, ceilings from settings)
    from dfe_engine.synthetic_data.autostart import start_autostart
    from dfe_engine.synthetic_data.credential import stream_credential
    from dfe_engine.synthetic_data.service import SyntheticDataService, own_receiver_hosts

    app.state.synthetic_data = SyntheticDataService(
        settings.synthetic_data,
        own_receivers=own_receiver_hosts(settings),
        tls=settings.outbound_tls("synthetic-stream"),
    )
    # Standing demo streams - only when an operator configured autostart.
    app.state.synthetic_autostart = start_autostart(
        app.state.synthetic_data,
        settings.synthetic_data,
        credential=functools.partial(
            stream_credential, registry=app.state.org_registry, secrets=app.state.dfe_secrets
        ),
    )

    # ClickHouse gates the FIRST ready alone, so a roll-out with wrong settings
    # stops. After that the pod stays in the Service whatever ClickHouse does,
    # because sign-in and every setting work without it. The probe is a single
    # bounded ping that BYPASSES the resilience retry/auto-wake budget (a kubelet
    # poll must fail fast and must never wake a paused CH Cloud).
    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager

    ch_manager = ClickHouseManager.get_instance(
        {
            "ch_host": settings.clickhouse.host,
            "ch_port": settings.clickhouse.port,
            "ch_username": settings.clickhouse.username,
            "ch_password": settings.clickhouse.password,
            "ch_secure": settings.clickhouse.secure,
            "ch_ca_cert": settings.clickhouse.ca_cert,
        }
    )
    health.register_ready_check("clickhouse", _until_first_pass(ch_manager.ping))
    app.state.clickhouse_watch = asyncio.create_task(
        _watch_reachable(
            ch_manager.ping,
            app.state.api_metrics.clickhouse_reachable,
            settings.clickhouse.reachability_interval_seconds,
        ),
        name="clickhouse-watch",
    )

    # The schema half of the first ready, so every app downstream has ONE thing to
    # wait on. A failed apply leaves the pod up and NotReady with the cause on GET
    # /api/v1/system/schema. Liveness is untouched, so it is never restarted out
    # from under an operator reading it.
    from dfe_engine.schema.phase import schema_ready

    health.register_ready_check("schema", _until_first_pass(schema_ready))

    # Each api-mode provider's groups resync on its own sync_interval, not only on POST .../sync.
    if settings.auth.oidc_group_sync_enabled:
        from dfe_engine.auth.oidc.scheduler import OidcSyncScheduler
        from dfe_engine.governance.ch import request_ch_rbac_reconcile

        scheduler = OidcSyncScheduler(
            bindings=settings.auth.source_provider_bindings,
            group_store=app.state.group_store,
            metrics=app.state.oidc_sync_metrics,
            on_groups_created=functools.partial(request_ch_rbac_reconcile, state=app.state),
            registry=app.state.oidc_provider_registry,
            secrets=app.state.dfe_secrets,
            tick_seconds=settings.auth.oidc_group_sync_tick_seconds,
        )
        app.state.oidc_group_sync = asyncio.create_task(
            scheduler.run_forever(), name="oidc-group-sync"
        )

    # dulwich's gc is off in the deploy-repo clone, so its packs are consolidated here.
    if gitcrud is not None:
        from dfe_engine.gitops.consolidation import consolidate_forever

        app.state.gitops_consolidation = asyncio.create_task(
            consolidate_forever(gitcrud.repo, settings.gitops.pack.interval_seconds),
            name="gitops-consolidation",
        )

    # In the background: the registry is the internet's, so startup and readiness never wait on it.
    from dfe_engine.gitops.pins import load_pins, stack_version
    from dfe_engine.stack_resolve import resolve_into

    app.state.resolved_stack = None
    read_pin = None
    if gitcrud is not None:
        deploy_repo = gitcrud

        def read_pin() -> str | None:
            # The pins are read as deployment_facts reads them, and they win over the registry.
            if not deploy_repo.repo.attached:
                return None
            with deploy_repo.reading():
                return stack_version(load_pins(deploy_repo.repo_path))

    app.state.stack_resolution = asyncio.create_task(
        resolve_into(app.state, settings, read_pin), name="stack-resolution"
    )

    # In the background: it reads the deploy repo, which may call the forge, and startup never waits on that.
    from dfe_engine.stack_version_check import report_stack_versions

    def report_versions() -> None:
        app.state.stack_version_report = asyncio.create_task(
            asyncio.to_thread(report_stack_versions, settings, gitcrud),
            name="stack-version-report",
        )

    report_versions()

    # What main holds is brought into step here on a timer, whoever wrote it: a merged
    # review, a pack, or an engine that stopped before it finished.
    if gitcrud is not None:
        from dfe_engine.api.v1.packs import converge_main
        from dfe_engine.auth.account_durability import settle_kept_passwords
        from dfe_engine.governance.ch.trigger import request_every

        loop = asyncio.get_running_loop()

        def run_timed_pass() -> Any:
            settle_kept_passwords(gitcrud, app.state.account_store)
            # On the app's loop, which owns the HyperDX client the pass writes through.
            merged = asyncio.run_coroutine_threadsafe(converge_main(app), loop).result()
            # A merged review changes inputs no write here saw. The pass skips when none did.
            if (feeds_pass := getattr(app.state, "rule_feeds_pass", None)) is not None:
                feeds_pass.request()
            return merged

        app.state.merged_deploy_converge = ReconcileTrigger(
            run_timed_pass,
            metrics=ReconcileMetrics(app.state.metrics_manager),
            reconcile="merged_deploys",
        )
        app.state.source_ticker = asyncio.create_task(
            request_every(
                app.state.merged_deploy_converge, settings.gitops.converge_interval_seconds
            ),
            name="source-ticker",
        )
    else:
        # With no deploy repo nothing merges, and a delete left unfinished still needs retrying.
        from dfe_engine.api.v1.sources import converge_merged_deploys
        from dfe_engine.governance.ch.trigger import request_every

        loop = asyncio.get_running_loop()

        def finish_source_deletes() -> Any:
            deletes = converge_merged_deploys(app, deploys=False)
            return asyncio.run_coroutine_threadsafe(deletes, loop).result()

        app.state.source_delete_retry = ReconcileTrigger(
            finish_source_deletes,
            metrics=ReconcileMetrics(app.state.metrics_manager),
            reconcile="merged_deploys",
        )
        app.state.source_ticker = asyncio.create_task(
            request_every(app.state.source_delete_retry, settings.gitops.converge_interval_seconds),
            name="source-ticker",
        )

    if gitcrud is not None:
        _run_feeds_in_the_background(app, settings)

    from dfe_engine.api.mirror_retry import start_mirror_retry

    app.state.mirror_retry = start_mirror_retry(app)

    async def attach_deploy_repo() -> None:
        """One try at what start does with the deploy repo, for one that was not there."""
        from dfe_engine.api.v1.oidc_providers import refresh_relying_party
        from dfe_engine.api.write_turn import background_write_turn
        from dfe_engine.governance.ch import TRIGGER_ATTRIBUTES

        crud: Any = app.state.gitcrud
        with _named_step("clone"):
            await asyncio.to_thread(crud.repo.ensure)
        # The write turn reads request.app, as an API write does.
        request = Request({"type": "http", "method": "POST", "app": app, "headers": []})
        # Every other caller is answered 503 until the steps below have run.
        with crud.repo.taking_up():
            # What was fixed on the remote since the last try is read on this one.
            with _named_step("fetch"):
                await asyncio.to_thread(crud.repo.refresh)
            with _named_step("schema"):
                state = await asyncio.to_thread(run_schema_pass)
            async with background_write_turn(request):
                taken = await asyncio.to_thread(
                    start_from_stored_content, crud, tables_converged=state.converged
                )
                # The timer settles only what the app's own store lists.
                app.state.account_store.unsettled.update(taken.stores[0].unsettled)
                app.state.account_store.unpublished.update(taken.stores[0].unpublished)
                crud.repo.release()
        await asyncio.to_thread(app.state.sync_bearer_tokens)
        # Seeding may have finished an org's delete, which takes its sign-in providers.
        await refresh_relying_party(app)
        if state.transient:
            earlier = getattr(app.state, "schema_retry", None)
            if earlier is not None:
                await asyncio.to_thread(earlier.close, 10.0)
            retry_schema_pass()
        request_converge(app.state)
        request_view_converge(app.state)
        for name in (*TRIGGER_ATTRIBUTES, "saved_objects_reconcile"):
            trigger = getattr(app.state, name, None)
            if trigger is not None:
                trigger.request()
        await ensure_topics()
        if taken.reconciled:
            sweep_topics(taken.transforms)
        report_versions()

    if gitcrud is not None and not attached:
        from dfe_engine.gitcrud.attach import until_done

        app.state.deploy_repo_attach = asyncio.create_task(
            until_done(gitcrud.repo, attach_deploy_repo), name="deploy-repo-attach"
        )

    health.set_started()
    health.set_ready()
    logger.info("DFE Engine API started", port=settings.api.port)
    yield
    health.set_ready(False)
    deploy_repo_attach = getattr(app.state, "deploy_repo_attach", None)
    if deploy_repo_attach is not None:
        deploy_repo_attach.cancel()
        await asyncio.gather(deploy_repo_attach, return_exceptions=True)
    stack_resolution = getattr(app.state, "stack_resolution", None)
    if stack_resolution is not None:
        stack_resolution.cancel()
        await asyncio.gather(stack_resolution, return_exceptions=True)
    stack_version_report = getattr(app.state, "stack_version_report", None)
    if stack_version_report is not None:
        stack_version_report.cancel()
        await asyncio.gather(stack_version_report, return_exceptions=True)
    clickhouse_watch = getattr(app.state, "clickhouse_watch", None)
    if clickhouse_watch is not None:
        clickhouse_watch.cancel()
        await asyncio.gather(clickhouse_watch, return_exceptions=True)
    oidc_group_sync = getattr(app.state, "oidc_group_sync", None)
    if oidc_group_sync is not None:
        # A sync writes group files and asks for a reconcile, so it stops before both close.
        oidc_group_sync.cancel()
        await asyncio.gather(oidc_group_sync, return_exceptions=True)
    gitops_consolidation = getattr(app.state, "gitops_consolidation", None)
    if gitops_consolidation is not None:
        gitops_consolidation.cancel()
        await asyncio.gather(gitops_consolidation, return_exceptions=True)
    engine_sources_registration = getattr(app.state, "engine_sources_registration", None)
    if engine_sources_registration is not None:
        await engine_sources_registration.stop()
    stranded_topic_sweep = getattr(app.state, "stranded_topic_sweep", None)
    if stranded_topic_sweep is not None:
        stranded_topic_sweep.cancel()
        await asyncio.gather(stranded_topic_sweep, return_exceptions=True)
    startup_topic_ensure = getattr(app.state, "startup_topic_ensure", None)
    if startup_topic_ensure is not None:
        startup_topic_ensure.cancel()
        await asyncio.gather(startup_topic_ensure, return_exceptions=True)
    for ticker in (
        getattr(app.state, "source_ticker", None),
        getattr(app.state, "ch_rbac_ticker", None),
    ):
        if ticker is not None:
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
    rule_pass = getattr(app.state, "rule_pass", None)
    if rule_pass is not None:
        rule_pass.stop()
    for feed_task in (
        getattr(app.state, "feed_fetch", None),
        getattr(app.state, "rule_feeds_ticker", None),
    ):
        if feed_task is not None:
            feed_task.cancel()
            await asyncio.gather(feed_task, return_exceptions=True)
    rule_feeds_pass = getattr(app.state, "rule_feeds_pass", None)
    if rule_feeds_pass is not None:
        await asyncio.to_thread(rule_feeds_pass.close, 10.0)
    source_delete_retry = getattr(app.state, "source_delete_retry", None)
    if source_delete_retry is not None:
        await asyncio.to_thread(source_delete_retry.close, 10.0)
    merged_deploy_converge = getattr(app.state, "merged_deploy_converge", None)
    if merged_deploy_converge is not None:
        # A run reads the registries and the deploy repo, so it ends before they close.
        await asyncio.to_thread(merged_deploy_converge.close, 10.0)
    from dfe_engine.governance.ch import TRIGGER_ATTRIBUTES

    for attribute in (*TRIGGER_ATTRIBUTES, "saved_objects_reconcile"):
        reconcile_trigger = getattr(app.state, attribute, None)
        if reconcile_trigger is not None:
            # A run reads the org and group stores, so it ends before the stores close.
            await asyncio.to_thread(reconcile_trigger.close, 10.0)
    mirror_retry = getattr(app.state, "mirror_retry", None)
    if mirror_retry is not None:
        from dfe_engine.kube_health import kube_health

        kube_health().on_failed(None)
        # A sync reads the org and destination registries, so it ends before they close.
        await asyncio.to_thread(mirror_retry.close, 10.0)
    schema_retry = getattr(app.state, "schema_retry", None)
    if schema_retry is not None:
        # A pass seeds the core sources through the registry, so it ends before the registries close.
        await asyncio.to_thread(schema_retry.close, 10.0)
    retention_converge = getattr(app.state, CONVERGE_ATTRIBUTE, None)
    if retention_converge is not None:
        # A pass reads the registry and the deploy repo, so it ends before they close.
        await asyncio.to_thread(retention_converge.close, 10.0)
    view_converge = getattr(app.state, VIEW_CONVERGE, None)
    if view_converge is not None:
        await asyncio.to_thread(view_converge.close, 10.0)
    autostart_tasks = getattr(app.state, "synthetic_autostart", [])
    for task in autostart_tasks:
        task.cancel()
    if autostart_tasks:
        # Await the cancellations so sink teardown (HTTP client close) runs.
        import asyncio

        await asyncio.gather(*autostart_tasks, return_exceptions=True)
    shutdown_registries()
    appconfig.judge_writes_by(None)
    from dfe_engine.source.registry import read_tenancy_from

    read_tenancy_from(None)
    logger.info("DFE Engine API stopped")


def create_app(
    settings: DFESettings | None = None,
    cors_origins: list[str] | None = None,
    health_manager: HealthManager | None = None,
    metrics_manager: Any | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        settings: DFE settings. Defaults to ``load_settings()``.
        cors_origins: CORS allowed origins. Overrides ``settings.api.cors_origins``.
        health_manager: the ``HealthManager`` the readiness state lives on. Under
            the ``dfe-engine`` daemon this is ServiceApp's OWN manager -- the same
            instance scalo's observability server serves on ``/readyz`` -- so the
            lifespan's ``set_ready`` and the probe agree. Left ``None`` (standalone
            ``create_app()`` / tests) a fresh manager is created.
        metrics_manager: the scalo ``MetricsManager`` the engine's own counters
            register on. Under the daemon this is ServiceApp's, the one its
            observability server serves on ``/metrics``, so the process runs one
            exporter. Left ``None`` those counters record nothing.

    Returns:
        Configured FastAPI application.
    """
    settings = settings or load_settings()
    e2e_docs = e2e_routes_enabled(settings)
    docs = docs_served(settings)

    openapi_tags = None
    if e2e_docs:
        from dfe_engine.api.e2e import E2E_OPENAPI_TAG

        openapi_tags = [E2E_OPENAPI_TAG]
    app = FastAPI(
        title="DFE Engine API",
        description=(
            "Configuration, scheduling and query API for the Data Fusion Engine.\n\n"
            "Every route sits under `/api/v1` on the engine URL your deployment "
            "publishes. Get a token with `POST /api/v1/auth/login` (JSON body "
            "`username` and `password`, the console's accounts work here), then "
            "send it as `Authorization: Bearer <token>` on every other call."
        ),
        version=__version__,
        lifespan=lifespan,
        # The e2e server mounts its own /docs with a spec selector.
        docs_url="/docs" if docs and not e2e_docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_tags=openapi_tags,
        # The request histogram is scalo's middleware below. FastAPI's own would count each twice.
        telemetry={**FASTAPI_TELEMETRY, "metrics": False},
        # Every operation id comes from its path, so the UI, CLI and MCP share one name for it.
        generate_unique_id_function=HIERARCHY.unique_id,
    )

    app.state.settings = settings
    # Rebind the local so the health router below and the lifespan's set_ready
    # act on ONE manager. (Daemon: ServiceApp's own, served on 9090 /readyz.)
    health_manager = health_manager or HealthManager()
    app.state.health_manager = health_manager

    # The routes reach these through app.state, so each set is built once per app.
    from dfe_engine.api.e2e.seed.metrics import SeedMetrics
    from dfe_engine.api.metrics import ApiMetrics
    from dfe_engine.auth.oidc.rp import LoginMetrics
    from dfe_engine.auth.oidc.sync import SyncMetrics
    from dfe_engine.kube_health import KubeMetrics, kube_health
    from dfe_engine.schema.metrics import SchemaMetrics
    from dfe_engine.yaml_health import YamlWriteMetrics, write_health

    app.state.metrics_manager = metrics_manager
    app.state.api_metrics = ApiMetrics(metrics_manager)
    app.state.schema_metrics = SchemaMetrics(metrics_manager)

    from dfe_engine.auth.login_throttle import LoginThrottle

    app.state.login_throttle = LoginThrottle(settings.auth.login_throttle)

    from dfe_engine.log_limit import LineLimit

    # A refused token's reason is logged once a minute, and the counter takes every one.
    app.state.bearer_refused_log = LineLimit(period_seconds=60)

    from dfe_engine.backing.observed import SizingCache

    app.state.observed_sizing = SizingCache()

    from dfe_engine.clickhouse.clickhouse_manager import SharedAttempt

    # Two first view requests build one executor between them.
    app.state.view_build = SharedAttempt()
    app.state.seed_metrics = SeedMetrics(metrics_manager)
    app.state.oidc_sync_metrics = SyncMetrics(metrics_manager)
    app.state.oidc_login_metrics = LoginMetrics(metrics_manager)
    from dfe_engine.governance.ch import ProjectionSkips

    # One for the app, so a background reconcile and the governance endpoint log a skip once between them.
    app.state.ch_projection_skips = ProjectionSkips(metrics_manager)
    # Every store writes YAML without the app in reach, so its refusals count process-wide.
    write_health().bind(YamlWriteMetrics(metrics_manager))
    kube_health().bind(KubeMetrics(metrics_manager))

    # Parsed once here, so a bad entry is logged and counted once rather than per request.
    from dfe_engine.admin_links import AdminLinkMetrics, AdminLinks, parse_links

    app.state.admin_links = AdminLinks(
        parse_links(settings.deployment.admin_links, AdminLinkMetrics(metrics_manager)),
        tls=settings.outbound_tls("admin-links"),
    )

    # Core-resource write guard (register before CORS so 409 responses still get CORS headers)
    from dfe_engine.api.middleware.core_resource_guard import install_core_resource_guard

    install_core_resource_guard(app)

    from dfe_engine.api.middleware.console_reads import ConsoleReadMiddleware

    app.add_middleware(
        ConsoleReadMiddleware,
        budget_seconds=settings.clickhouse.interactive_budget_seconds,
    )

    # Outside the guard, which reads every write body whole. Inside CORS, so a 413 has its headers.
    from dfe_engine.api.body_limits import RequestBodyCapMiddleware

    app.add_middleware(RequestBodyCapMiddleware)

    # CORS
    origins = cors_origins or settings.api.cors_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # A browser hides every other response header from a cross-origin caller.
        expose_headers=["ETag", "Retry-After", "X-DFE-Review-Required", "X-DFE-PR-Url"],
    )

    # Session cookie for the OIDC relying-party flow: Authlib's starlette client
    # stashes the OAuth state + nonce in request.session across the login/callback
    # redirect. Keyed by session_secret (>= jwt_secret's 32-byte floor when it
    # falls back). Not used by any other request path.
    from dfe_engine.auth.oidc.session import Sha384SessionMiddleware

    app.add_middleware(
        Sha384SessionMiddleware,
        secret_key=settings.api.session_secret or settings.api.jwt_secret,
        same_site="lax",
        https_only=not is_dev_posture(settings.env),
    )

    # Added last so it is the outermost middleware: every route below it reads the
    # scheme and client address the trusted gateway forwarded, which is what keeps
    # the OIDC redirect_uri on the https the caller arrived on and the audit trail
    # on the caller's address. Lives in the app, not the ASGI server, so one setting
    # decides trust whatever serves it. Parsed here so a bad entry stops startup.
    from dfe_engine.api.middleware.forwarded_headers import (
        ForwardedHeadersMiddleware,
        TrustedProxies,
    )

    app.add_middleware(
        ForwardedHeadersMiddleware,
        trusted=TrustedProxies.parse(settings.api.forwarded_allow_ips),
    )

    # The access line, in place of uvicorn's: it names the route, so no path value reaches it.
    from dfe_engine.api.middleware.access_log import AccessLogMiddleware

    app.add_middleware(AccessLogMiddleware)

    # Outermost of all, so a request's duration covers the whole stack. The app
    # status page reads its rate, error rate and p95 from this one histogram.
    if metrics_manager is not None:
        from scalo.metrics.http_server import HttpServerMetricsMiddleware

        app.add_middleware(HttpServerMetricsMiddleware, metrics=metrics_manager)

    # API routes
    from dfe_engine.api.v1 import build_v1_router

    app.include_router(build_v1_router(), prefix="/api")

    if e2e_docs:
        from dfe_engine.api.e2e import router as e2e_router

        app.include_router(e2e_router, prefix="/api")
        logger.warning("e2e-server routes mounted at /api/e2e")

    # JWKS + OIDC discovery (/.well-known/*) - public, so peers verify DFE tokens
    from dfe_engine.api.well_known import router as well_known_router

    app.include_router(well_known_router)

    # K8s health probes -- /livez and /readyz, the whole surface (no aliases)
    # include_in_schema=False: probes are not API surface, AND scalo's health
    # router returns `-> JSONResponse` (an unresolved ForwardRef under future
    # annotations) that breaks Pydantic OpenAPI generation. These routes nest
    # BELOW app.routes, so a path-based strip over app.routes silently matches
    # nothing (it did after the FastAPI/pydantic/scalo sweep) - excluding at the
    # include is the only reliable point. get_openapi recurses and would
    # otherwise pull in their JSONResponse stream_item_field.
    app.include_router(create_health_router(health_manager), include_in_schema=False)

    # /metrics is NOT mounted here (#106). It was unauthenticated on the
    # public API port. scalo's ServiceApp now serves it on the dedicated
    # observability port (9090), off the ingress-exposed 8000. The scrape and
    # the kubelet probes both target 9090 (see the chart). Health stays mounted
    # here too, on the SAME shared HealthManager, so 8000 and 9090 never
    # disagree -- but 9090 is the authoritative probe target.

    # Custom OpenAPI schema with Bearer auth
    from dfe_engine.api.deps import guarded_operations
    from dfe_engine.api.errors import declare_auth_errors, install_exception_handlers
    from dfe_engine.auth.rbac_scopes import scopes_dict

    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
        )
        components = schema.setdefault("components", {})
        # The console generates its scope constants from this, with the API types.
        components.setdefault("schemas", {})["RbacScope"] = {
            "type": "string",
            "enum": list(scopes_dict.values()),
            "x-enumNames": list(scopes_dict),
        }
        components["securitySchemes"] = {
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
                "description": "JWT Bearer token from /api/v1/auth/login",
            }
        }
        # A public route (login, setup status, OIDC, SCIM discovery) takes no token.
        for _path, operation in guarded_operations(schema, app.routes):
            operation.setdefault("security", [{"BearerAuth": []}])
        declare_auth_errors(schema, app.routes)
        if e2e_docs:
            from dfe_engine.api.e2e_docs import split_openapi

            api_schema, _ = split_openapi(schema)
            app.openapi_schema = api_schema
        else:
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
    # Wraps custom_openapi, so it must follow it, and the engine's handlers follow scalo's.
    install(app, HIERARCHY, catch_unhandled=False)
    install_exception_handlers(app)

    if settings.mcp.enabled:
        # Imported only here, so an engine with MCP off never loads the MCP SDK.
        from dfe_engine.api.mcp_server import mount_mcp

        mount_mcp(app, settings)

    if e2e_docs:
        from dfe_engine.api.e2e_docs import install_e2e_swagger

        install_e2e_swagger(app)

    return app
