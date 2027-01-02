"""
Root conftest.py for DFE Engine tests.

Test structure:
- tests/unit/       - Unit tests (no external dependencies)
- tests/integration/ - Integration tests (require ClickHouse)
- tests/e2e/        - End-to-end tests

Markers:
- @pytest.mark.unit         - Unit tests (default)
- @pytest.mark.integration  - Integration tests
- @pytest.mark.e2e          - End-to-end tests
- @pytest.mark.slow         - Slow running tests

Run examples:
    pytest tests/unit/                      # Run all unit tests
    pytest -m integration                   # Run integration tests only
    pytest -m "not integration"             # Skip integration tests
    hyperi-ci run test                      # Parallel, workers sized from free CPU and memory
"""

import faulthandler
import os
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from weakref import WeakValueDictionary

import pytest
from anyio.from_thread import BlockingPortal
from fastapi.testclient import TestClient
from scalo.config import settings as scalo_settings
from scalo.logger import logger, setup

# Shared RBAC test fixtures (client_as + the canonical fixture identities).
# Registered at the root so `client_as` is available wherever the app/api_settings
# fixtures exist (the API test tree).
# scalo's plugin gives the run its one ClickHouse, shared by every xdist worker.
pytest_plugins = [
    "tests.support.rbac_fixtures",
    "tests.support.arg_order",
    "scalo.deployment.test_support.pytest_plugin",
]

# --------------------------------------------------------------------------
# Test-session guard 1/2: never start a live OTLP metrics/trace/log exporter.
# There is no OTLP collector at localhost:4317 in CI (or most dev machines). A
# live PeriodicExportingMetricReader/OTLPMetricExporter would retry on every
# export and block on shutdown ("Can't shutdown multiple times"), hanging the
# run. scalo>=2.29.7 already defaults the endpoint off, but pin it hard here so
# a stray OTEL_EXPORTER_OTLP_ENDPOINT / metrics config can never turn it back on
# under test. setdefault so an explicit override still wins if a test needs one.
for _otel_key, _otel_val in (
    ("OTEL_SDK_DISABLED", "true"),
    ("OTEL_METRICS_EXPORTER", "none"),
    ("OTEL_TRACES_EXPORTER", "none"),
    ("OTEL_LOGS_EXPORTER", "none"),
):
    os.environ.setdefault(_otel_key, _otel_val)

# Never post to the release endpoint. Each ServiceApp reads version_check.enabled
# under its own env prefix, and code run outside an app reads no env var, so pin it there too.
for _prefix in ("DFE_ENGINE_API_", "DFE_ENGINE_"):
    os.environ.setdefault(f"{_prefix}VERSION_CHECK__ENABLED", "false")
scalo_settings.set("version_check.enabled", False)

# --------------------------------------------------------------------------
# Set the engine's logger up once a session. Loguru's default sink prints the message alone,
# so a failure loses `error=` and every other field, and it scrubs nothing. The writer thread
# is off so a line lands in the capture of the test that logged it. The scrubber is off: it
# rewrites the record a test's own sink then reads, so a test couldn't check what was logged.
os.environ.setdefault("LOG_ENQUEUE", "0")
setup(log_format="text", mask_sensitive=False, otel_tracing=False)

# --------------------------------------------------------------------------
# Declare the dev posture explicitly. `DFE_ENGINE_ENV` defaults to "production", and
# under that posture `DFESettings` refuses `auth.enabled: False` -- it would hand
# an unauthenticated request the admin role. Most tests here construct settings
# with auth off and want exactly the dev semantics, so say so rather than relying
# on a default that also has to be safe for a real deployment.
#
# setdefault, so a test run that deliberately wants the production posture
# (test_settings.py's own posture cases construct DFESettings directly) is not
# overridden.
os.environ.setdefault("DFE_ENGINE_ENV", "test")
os.environ.setdefault("DFE_ENGINE_AUTH_ENABLED", "false")

# Load this tree's own .env, filling only what the shell and the guards above left
# unset, so a developer .env cannot flip the test posture.
try:
    from dotenv import load_dotenv

    env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)
        logger.info(f"Loaded environment from {env_path}")
except ImportError:
    pass  # python-dotenv not installed, rely on shell-exported vars

# Reset settings to pick up dotenv values
try:
    from dfe_engine.settings import reset_settings

    reset_settings()
except ImportError:
    pass

# --------------------------------------------------------------------------
# Test-session guard: CH connections must FAIL FAST, never block the run.
#
# A hermetic unit/api test has no ClickHouse. When an endpoint (or the app
# lifespan) opens a CH connection, scalo's ReconnectingResilience retries a
# refused connection for the FULL budget - 60s per op, up to 300s while a
# CH-Cloud wake is in flight (settings.clickhouse.resilience). A handful of
# such ops stalled the suite for 30-70+ min and timed out CI. The connection
# REFUSED itself is instant (~2ms). It is the 60s retry budget that hangs.
#
# Shrink the DEFAULT resilience budget to ~50ms for the test session, so a
# CH-down op still raises ServiceUnavailable (-> API 503, semantics preserved)
# but in milliseconds, not minutes. This reaches BOTH direct-constructed test
# settings (which bypass the env cascade) and load_settings(). The CH resilience
# UNIT tests pass their budgets EXPLICITLY, so this default change never touches
# them. Integration tests hit a READY CH (first attempt succeeds, no retry), so
# the budget is irrelevant there too.
try:
    from dfe_engine.settings import ClickHouseResilienceSettings, ClickHouseSettings

    for _ch_field, _ch_val in (
        ("budget_seconds", 0.05),
        ("waking_budget_seconds", 0.05),
        ("wait_initial", 0.01),
        ("wait_max", 0.02),
    ):
        ClickHouseResilienceSettings.model_fields[_ch_field].default = _ch_val
    ClickHouseResilienceSettings.model_rebuild(force=True)
    # A hunt save waits this one out, and three saves outlast the schedule's 15 s retry.
    ClickHouseSettings.model_fields["interactive_budget_seconds"].default = 0.05
    ClickHouseSettings.model_rebuild(force=True)
except Exception:  # never let a settings refactor break test collection
    pass

# Same guard for a deploy-repo write: a test whose remote is unreachable fails in
# milliseconds instead of retrying for the production budget. Tests of the retry
# itself pass their own GitopsWriteSettings.
try:
    from dfe_engine.settings import GitopsWriteSettings

    for _gw_field, _gw_val in (
        ("budget_seconds", 0.05),
        ("wait_initial", 0.01),
        ("wait_max", 0.02),
    ):
        GitopsWriteSettings.model_fields[_gw_field].default = _gw_val
    GitopsWriteSettings.model_rebuild(force=True)
except Exception:  # never let a settings refactor break test collection
    pass

# --------------------------------------------------------------------------
# Test-session guard: HTTP calls must FAIL FAST, never wait the retry budget.
#
# scalo's HttpClient / AsyncHttpClient (used by the HyperDX client, OIDC IdP
# adapters, the gitops forge, storage + query backends, service health probes,
# the CH-Cloud + Redpanda-Cloud control planes, and the auto-CLI) retry with
# Stamina - 3 attempts with exponential backoff by default. Against an
# unreachable dependency that is up to ~90s of real sleeping per call. Stamina's
# own test mode disables the backoff AND caps attempts at 1, so a would-be
# outbound call fails in ~0s (single attempt) instead of waiting the budget.
# Unit tests already stub their outbound calls. This is the backstop so a test
# that forgets can never wait-forever on HTTP. scalo tests the retry engine
# itself, so nothing here needs the real backoff.
try:
    import stamina

    stamina.set_testing(True, attempts=1)
except ImportError:  # stamina ships with scalo[http], skip if absent
    pass


# pytest-timeout's timer is a Python thread: it can't fire while a C call holds the GIL,
# and a failed setup or call cancels it before teardown. A C watchdog covers both.
_WATCHDOG_MARGIN = 60.0
_WATCHDOG_FD = pytest.StashKey[int]()
_WATCHDOG_DEADLINE = pytest.StashKey[float]()


# --------------------------------------------------------------------------
# Test-session guard: a second TestClient of a running app shares its event loop.
#
# An engine has one loop. A client on a loop of its own is never woken by a lock that the
# app's loop hands over (api/write_turn.py), so its request waits until the test times out.
_running_clients: WeakValueDictionary[int, TestClient] = WeakValueDictionary()
_enter_client = TestClient.__enter__
_own_portal = TestClient._portal_factory


def _enter_running(self: TestClient) -> TestClient:
    _enter_client(self)
    _running_clients[id(self.app)] = self
    return self


@contextmanager
def _portal_of_the_app(self: TestClient) -> Generator[BlockingPortal]:
    running = _running_clients.get(id(self.app))
    if self.portal is None and running is not None and running.portal is not None:
        yield running.portal
        return
    with _own_portal(self) as portal:
        yield portal


TestClient.__enter__ = _enter_running
TestClient._portal_factory = _portal_of_the_app


def pytest_configure(config: pytest.Config) -> None:
    """Cap the HTTP client loggers, and keep the stderr the watchdog writes to.

    ``log_cli_level`` prints INFO, so without the engine's cap every request URL a
    test sends, a user's login in a directory lookup included, lands in the run's log.
    """
    from dfe_engine.api import cap_http_client_loggers

    cap_http_client_loggers()
    # Output capture redirects stderr during a test, and a dump into it dies with the worker.
    capture = config.pluginmanager.getplugin("capturemanager")
    with capture.global_and_fixture_disabled() if capture else nullcontext():
        config.stash[_WATCHDOG_FD] = os.dup(sys.stderr.fileno())


def pytest_unconfigure(config: pytest.Config) -> None:
    """Close the watchdog's stderr."""
    if _WATCHDOG_FD in config.stash:
        os.close(config.stash[_WATCHDOG_FD])


def _arm_watchdog(config: pytest.Config, deadline: float) -> None:
    """Arm faulthandler to exit the worker with every thread's stack at ``deadline``."""
    seconds = max(deadline - time.monotonic(), 1.0)
    faulthandler.dump_traceback_later(seconds, exit=True, file=config.stash[_WATCHDOG_FD])


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_set_timer(item: pytest.Item, settings) -> None:
    """Arm the watchdog wherever pytest-timeout arms its timer, a margin past the item's timeout."""
    deadline = time.monotonic() + settings.timeout + _WATCHDOG_MARGIN
    item.stash[_WATCHDOG_DEADLINE] = deadline
    _arm_watchdog(item.config, deadline)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None]:
    """Re-arm the watchdog over teardown, which a failed setup or call leaves unguarded."""
    deadline = item.stash.get(_WATCHDOG_DEADLINE, None)
    if deadline is None:
        return (yield)
    _arm_watchdog(item.config, max(deadline, time.monotonic() + _WATCHDOG_MARGIN))
    try:
        return (yield)
    finally:
        faulthandler.cancel_dump_traceback_later()


@pytest.fixture(autouse=True)
def _stop_config_stores() -> Generator[None]:
    """Stop what a test left polling: a second engine's registries, or one started by hand.

    Each left store polls on a thread of its own for the rest of the worker's life.
    """
    from scalo.config.directory_store import DirectoryConfigStore

    from dfe_engine.fieldmap.registry import FieldMapRegistry

    stores: list[DirectoryConfigStore] = []
    maps: list[FieldMapRegistry] = []
    start, on_change = DirectoryConfigStore.start, FieldMapRegistry.on_change

    def started(self: DirectoryConfigStore) -> None:
        stores.append(self)
        start(self)

    def watched(self: FieldMapRegistry, listener: Callable[[], None]) -> None:
        maps.append(self)
        on_change(self, listener)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(DirectoryConfigStore, "start", started)
        patched.setattr(FieldMapRegistry, "on_change", watched)
        yield
    for registry in maps:
        registry.close()
    for store in stores:
        store.stop()


def pytest_collection_modifyitems(config, items):
    """Auto-mark tests based on their location."""
    for item in items:
        # Get the test file path relative to tests/
        test_path = Path(item.fspath)

        if "integration" in test_path.parts:
            item.add_marker(pytest.mark.integration)
        elif "e2e" in test_path.parts:
            item.add_marker(pytest.mark.e2e)
        else:
            # Default to unit tests
            item.add_marker(pytest.mark.unit)


# Markers whose tests talk to real ClickHouse / Kafka. In-process tests under
# tests/e2e/ are auto-marked ``e2e`` but use TestClient and must NOT skip the
# hang guards - a local CH/Redpanda otherwise hangs lifespan startup.
REAL_INFRA_MARKERS = ("integration", "live")


@pytest.fixture(autouse=True)
def _no_clickhouse_bootstrap_hang(request, monkeypatch):
    """Test-session guard 2/2: stop the app lifespan blocking on ClickHouse.

    ``create_app()``'s lifespan runs ``bootstrap_clickhouse()``, which opens a
    REAL ClickHouse connection (default ``localhost:9000``) and, when CH is
    unreachable, retries for the full resilience budget (60s, up to 300s while a
    CH-Cloud wake is in flight) on EACH bootstrap DDL. A hermetic unit/api test
    that spins a ``TestClient`` blocks in ``__enter__`` (lifespan startup) for
    that whole budget - a handful of such tests stalled the suite for 30-70+ min
    and timed out CI (arc-runner, no collector, no CH at :9000).

    The api conftest already disables it via
    ``ClickHouseSettings(bootstrap_tables=False)``; this is the session-wide
    backstop for any app fixture that forgets (test_alerts, test_services,
    test_deployments, test_fieldmaps, ... build their own settings). Integration
    / live tests keep the REAL bootstrap - they run against a real CH fixture
    and must exercise the true startup path.
    """
    if any(request.node.get_closest_marker(m) for m in REAL_INFRA_MARKERS):
        return

    import dfe_engine.clickhouse.bootstrap as _chb
    from dfe_engine.schema.phase import SchemaBootstrapState

    # lifespan does `from ...bootstrap import bootstrap_clickhouse` at call time,
    # so patching the module attribute is picked up when the app starts up. The
    # stand-in returns the phase's own state shape, unknown, which is what a
    # deployment with the bootstrap switched off reports.
    monkeypatch.setattr(_chb, "bootstrap_clickhouse", lambda *a, **k: SchemaBootstrapState())


@pytest.fixture(autouse=True)
def _no_kafka_broker_calls(request, monkeypatch):
    """Test-session guard 3/3: no unit test reaches a real Kafka broker.

    A source deploy creates that source's topics, and the default deployment has
    a bus, with ``bootstrap_servers`` defaulting to ``localhost:9092``. Any
    test that deploys a source therefore spends the full 10s admin timeout on a
    box with no broker - and on a box that HAS one (a developer's local Redpanda)
    it creates that test's topics on it for real. Both are wrong for a unit test.

    Patching the AdminClient constructor, rather than the setting, keeps the
    ensure path itself under test: it still runs, and reports the broker as
    unreachable. A test wanting the real adapter patches this name itself, and a
    test wanting a specific outcome injects its own ``admin=``.
    """
    if any(request.node.get_closest_marker(m) for m in REAL_INFRA_MARKERS):
        return

    import dfe_engine.kafka.topics as _kt

    def _refuse(*_args, **_kwargs):
        raise RuntimeError("unit tests do not talk to a Kafka broker (conftest guard)")

    monkeypatch.setattr(_kt, "AdminClient", _refuse)


@pytest.fixture(autouse=True)
def _no_ch_rbac_reconcile_against_a_real_clickhouse(request, monkeypatch):
    """Test-session guard: no unit test reconciles CH RBAC against a real ClickHouse.

    The app reconciles at startup and after every org or group write, against
    ``settings.clickhouse`` -- ``localhost:8123`` by default, which is where a
    developer's local stack publishes its ClickHouse. The reconcile drops users and
    rewrites row policies, so a unit run would rewrite that stack.

    Refusing the admin client rather than switching the reconcile off keeps the
    path under test: startup and the change trigger still run it, and see it fail
    as they would a ClickHouse that is down. The lifespan and the governance
    endpoint import the name at call time, so the package attribute is what they
    get.
    """
    if any(request.node.get_closest_marker(m) for m in REAL_INFRA_MARKERS):
        return

    import dfe_engine.governance.ch as _ch_rbac
    import dfe_engine.governance.ch.bootstrap as _ch_rbac_bootstrap
    import dfe_engine.source.view_converge as _view_converge

    def _refuse(*_args, **_kwargs):
        raise RuntimeError("unit tests do not reconcile against a ClickHouse (conftest guard)")

    # The view converge asks the server its platform before any DDL, so it stops there too.
    monkeypatch.setattr(_view_converge, "platform_probe", _refuse)
    monkeypatch.setattr(_ch_rbac, "ch_admin_client", _refuse)
    monkeypatch.setattr(_ch_rbac_bootstrap, "ch_admin_client", _refuse)


@pytest.fixture(autouse=True)
def _no_saved_objects_cleared_in_a_real_clickhouse(request, monkeypatch):
    """Test-session guard: no unit test clears saved objects in a real ClickHouse.

    An org or group delete clears them in ``settings.clickhouse``, beside which a
    developer's local stack publishes its ClickHouse. Each test gets a stand-in holding
    the repository table, so the delete runs as it does with ClickHouse up.
    """
    if any(request.node.get_closest_marker(m) for m in REAL_INFRA_MARKERS):
        return

    from common.fake_repository_ch import FakeRepositoryCH

    from dfe_engine.repository.clearer import SavedObjects

    def _stand_in(saved: SavedObjects) -> FakeRepositoryCH:
        database = saved._settings.clickhouse.effective_data_database
        return FakeRepositoryCH(applied={(database, "repository")})

    monkeypatch.setattr(SavedObjects, "client", _stand_in)


@pytest.fixture(autouse=True)
def _no_hunt_schedule_published_to_a_real_clickhouse(request, monkeypatch):
    """Test-session guard: no unit test publishes a hunt schedule to a real ClickHouse.

    A publish switches off the scheduled hunts the test did not store. A client of the
    engine's own classes is refused, and a test's stand-in still takes the publish.
    """
    if any(request.node.get_closest_marker(m) for m in REAL_INFRA_MARKERS):
        return

    from clickhouse_connect.driver.client import Client

    import dfe_engine.hunts.schedule_publish as _publish
    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseClientWrapper

    real_publish = _publish.publish_hunt_schedule

    def _guarded(client, *args, **kwargs):
        if isinstance(client, Client | ClickHouseClientWrapper):
            raise RuntimeError("unit tests do not publish to a ClickHouse (conftest guard)")
        return real_publish(client, *args, **kwargs)

    monkeypatch.setattr(_publish, "publish_hunt_schedule", _guarded)


@pytest.fixture(autouse=True)
def _no_tenant_fence_against_a_real_clickhouse(request, monkeypatch):
    """Test-session guard: no unit test fences tables on a real ClickHouse client.

    ``fence_tables`` takes the client its caller built, so the source deploy route
    hands it the ClickHouse manager's own, outside the admin-client guard above.
    That client is the configured server, which beside a developer's local stack
    would issue row-policy DDL into it. A client of the real driver class is
    refused. A test's own stand-in still runs the fence.
    """
    if any(request.node.get_closest_marker(m) for m in REAL_INFRA_MARKERS):
        return

    from clickhouse_connect.driver.client import Client

    import dfe_engine.governance.ch.reconciler as _reconciler

    real_fence = _reconciler.fence_tables

    def _guarded(admin_client, **kwargs):
        if isinstance(admin_client, Client):
            raise RuntimeError("unit tests do not fence tables on a ClickHouse (conftest guard)")
        return real_fence(admin_client, **kwargs)

    # Restored by hand, the guard would come back when a test's own patch of this name is undone.
    monkeypatch.setattr(_reconciler, "fence_tables", _guarded)
