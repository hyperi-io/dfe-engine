#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_cli.py
#  Purpose:      dfe-hunt-runner CLI wiring - command registration + param mapping
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Smoke-test the CLI WIRING (the runner/worker/daemon are tested elsewhere).

Two things this module guarantees without touching a live ClickHouse (and without
mocking one - the settings->params split keeps it honest):
  1. both process entrypoints (``run``, ``materialise``) are registered, so the
     console script exposes them - asserted via the Typer ``--help`` output;
  2. ``_ch_params`` maps the ClickHouse settings to the raw-client kwargs - a pure
     settings->dict mapping, so a field rename fails here instead of silently at
     connect time.
  3. ``run`` rechecks the lookup databases after each reload, before it fires again,
     driven past its connect with fakes.

Executing ``run``/``materialise`` end-to-end needs a real CH. That is the Phase A
local-CH test, deliberately not attempted here.

The logger tests replace scalo's ``setup`` with a recorder and stop the command at
its settings load, so they prove the init order without installing a sink.
"""

import ssl
from collections.abc import Mapping
from types import SimpleNamespace

import pytest
import scalo._env_compat
from scalo.cli.error import LoggerError
from scalo.crypto import CryptoProfile, server_ssl_context
from scalo.logger import logger
from typer.testing import CliRunner

from dfe_engine.api import _DfeEngineApp
from dfe_engine.clickhouse.client_settings import JSON_DATES_AS_TEXT
from dfe_engine.clickhouse.tls import ClickHouseCaCertUnreadable
from dfe_engine.hunts import runner_cli as cli
from dfe_engine.hunts import schedule
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.lookups import LookupDatabaseError
from dfe_engine.hunts.schedule import phase_offset
from dfe_engine.hunts.schedule_mode import ScheduleMode, checkout_mode, read_settings
from dfe_engine.hunts.schedule_publish import spec_sources
from dfe_engine.settings import (
    DFESettings,
    HuntsSettings,
    SecretsSettings,
)
from tests.support.tls import handshake, mint_pki

runner = CliRunner()


class _StoppedAtSettings(Exception):
    """Raised in place of the settings load, so a command ends straight after logger init."""


@pytest.fixture
def setup_calls(monkeypatch) -> list[dict]:
    """Record each scalo logger ``setup`` call. The command stops at its settings load."""
    calls: list[dict] = []
    monkeypatch.setattr("scalo.logger.setup", lambda **kwargs: calls.append(kwargs))

    def _stop() -> None:
        raise _StoppedAtSettings

    monkeypatch.setattr(cli, "load_settings", _stop)
    # init_logger exports LOG_* and load_config sets scalo's global env prefix. Undo both.
    for name in ("LOG_LEVEL", "LOG_FORMAT"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(scalo._env_compat, "_prefix_override", scalo._env_compat._prefix_override)
    return calls


@pytest.mark.parametrize(("command", "tracing"), [("materialise", False), ("run", True)])
def test_each_command_sets_up_the_scalo_logger_once_before_settings(setup_calls, command, tracing):
    result = runner.invoke(cli.app, [command])

    assert isinstance(result.exception, _StoppedAtSettings)
    assert len(setup_calls) == 1
    assert setup_calls[0]["service_name"] == "dfe-hunt-runner"
    assert setup_calls[0]["otel_tracing"] is tracing


def test_log_level_and_format_env_reach_the_logger(setup_calls, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("LOG_FORMAT", "json")

    runner.invoke(cli.app, ["materialise"])

    assert setup_calls[0]["level"] == "DEBUG"
    assert setup_calls[0]["log_format"] == "json"


def test_the_cascade_loads_under_the_daemon_prefix(setup_calls, monkeypatch):
    monkeypatch.setattr(scalo._env_compat, "_prefix_override", None)
    monkeypatch.delenv("ENV_PREFIX", raising=False)

    runner.invoke(cli.app, ["materialise"])

    assert scalo._env_compat.env_prefix() == _DfeEngineApp()._make_app().env_prefix


def test_a_logger_that_cannot_start_stops_the_command(setup_calls, monkeypatch):
    def _broken(**_kwargs) -> None:
        raise OSError("sink unavailable")

    monkeypatch.setattr("scalo.logger.setup", _broken)

    result = runner.invoke(cli.app, ["materialise"])

    assert isinstance(result.exception, LoggerError)


def test_help_lists_both_commands():
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output
    assert "materialise" in result.output


def test_ch_params_maps_settings_fields():
    # A field rename (username -> user, secure typo, ...) must fail HERE, not
    # silently at connect time - so pin the exact settings -> get_client kwargs.
    #
    # env="test" because a bare DFESettings() defaults to the production posture,
    # which refuses the dev jwt placeholder. This test is about ClickHouse field
    # mapping, so it takes a dev posture rather than inventing a secret.
    settings = DFESettings(env="test")
    settings.clickhouse.host = "ch.internal"
    settings.clickhouse.port = 8123
    settings.clickhouse.username = "dfe"
    settings.clickhouse.password = "secret"
    settings.clickhouse.secure = True

    params = cli._ch_params(settings)
    pool = params.pop("pool_mgr")
    assert params == {
        "host": "ch.internal",
        "port": 8123,
        "username": "dfe",
        "password": "secret",
        "settings": JSON_DATES_AS_TEXT | {"max_execution_time": 300},
        "secure": True,
        "verify": True,
    }
    assert pool.connection_pool_kw["ssl_context"].minimum_version is ssl.TLSVersion.TLSv1_3


def test_ch_params_trusts_the_ca_cert_on_the_profile(tmp_path):
    pki = mint_pki(tmp_path)
    settings = DFESettings(env="test")
    settings.clickhouse.secure = True
    settings.clickhouse.ca_cert = str(pki.ca_file)

    context = cli._ch_params(settings)["pool_mgr"].connection_pool_kw["ssl_context"]
    server = server_ssl_context(
        CryptoProfile.CNSA2, cert_file=str(pki.server_cert), key_file=str(pki.server_key)
    )
    assert handshake(context, server) == "TLSv1.3"


def test_ch_params_refuses_an_unreadable_ca_cert(tmp_path):
    missing = tmp_path / "does-not-exist.pem"
    settings = DFESettings(env="test")
    settings.clickhouse.secure = True
    settings.clickhouse.ca_cert = str(missing)

    with pytest.raises(ClickHouseCaCertUnreadable, match="DFE_ENGINE_CLICKHOUSE_CA_CERT"):
        cli._ch_params(settings)


def test_ch_params_omits_tls_kwargs_when_insecure():
    settings = DFESettings(env="test")
    settings.clickhouse.secure = False

    assert cli._ch_params(settings) == {
        "host": settings.clickhouse.host,
        "port": settings.clickhouse.port,
        "username": settings.clickhouse.username,
        "password": settings.clickhouse.password,
        "settings": JSON_DATES_AS_TEXT | {"max_execution_time": 300},
    }


def test_spec_sources_carry_the_configured_detection_cap():
    settings = DFESettings(env="test")
    settings.hunts.rules_dir = "/rules"
    settings.hunts.max_detections_per_run = 250

    assert spec_sources(settings, "tenant_a") == {
        "rules_dir": "/rules",
        "default_target": "tenant_a.detection",
        "default_database": "tenant_a",
        "max_detections": 250,
        "lookup_databases": (),
        "columns_of": None,
    }


def test_spec_sources_carry_the_configured_lookup_databases():
    settings = DFESettings(env="test", hunts=HuntsSettings(lookup_databases=["threat", "geo"]))

    assert spec_sources(settings, "dfe")["lookup_databases"] == ("threat", "geo")


def test_a_cap_above_its_ceiling_is_cut_to_the_ceiling():
    settings = DFESettings(env="test")
    settings.hunts.max_detections_per_run = 50_000
    settings.hunts.max_detections_per_run_ceiling = 10_000

    assert spec_sources(settings, "dfe")["max_detections"] == 10_000


class _Ran(Exception):
    """Ends the run command's loop at the fake runner's fourth tick."""


class _Metrics:
    def __init__(self) -> None:
        self.smoothing: list[bool] = []

    def clickhouse_unavailable(self, *, stage: str, reason: str) -> None:
        pass

    def smoothing_enabled(self, on: bool) -> None:
        self.smoothing.append(on)


class _ScheduleClient:
    """A client whose hunt_schedule holds the rows given, as read_schedule reads them."""

    def __init__(self, rows: list[tuple[str, int, int]]) -> None:
        self.rows = rows
        self.inserted: list[list] = []

    def query(self, sql: str, **_kwargs):
        # The insert settings probe reads system.settings, which holds no schedule rows.
        rows = [(0,)] if "system.settings" in sql else [(h, i, o, 1) for h, i, o in self.rows]
        return type("R", (), {"result_rows": rows})()

    def insert(self, _table: str, rows: list[list], **_kwargs) -> None:
        self.inserted.extend(rows)


def _settings(hunt_dir: str = "") -> DFESettings:
    return DFESettings(env="test", hunts=HuntsSettings(hunt_dir=hunt_dir))


def _checkout(root, mode: str | None) -> str:
    """A deploy repo checkout storing *mode*, or none, and the hunt directory in it."""
    hunts = root / "config" / "hunts"
    hunts.mkdir(parents=True, exist_ok=True)
    stored = root / "governance" / "settings" / "hunts.yaml"
    stored.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        stored.unlink(missing_ok=True)
    else:
        stored.write_text(f"schedule_mode: {mode}\n", encoding="utf-8")
    return str(hunts)


@pytest.mark.parametrize(
    ("content", "want"),
    [
        pytest.param(None, ScheduleMode.SIMPLE, id="no_file"),
        pytest.param("schedule_mode: auto_level\n", ScheduleMode.AUTO_LEVEL, id="chosen"),
        pytest.param("schedule_mode: simple\n", ScheduleMode.SIMPLE, id="simple"),
        pytest.param("schedule_mode: sideways\n", ScheduleMode.SIMPLE, id="unknown_value"),
        pytest.param("- auto_level\n", ScheduleMode.SIMPLE, id="not_a_mapping"),
        pytest.param("", ScheduleMode.SIMPLE, id="empty_file"),
    ],
)
def test_the_runner_reads_the_mode_from_the_checkout_its_hunts_come_from(tmp_path, content, want):
    hunts = _checkout(tmp_path, None)
    if content is not None:
        (tmp_path / "governance" / "settings" / "hunts.yaml").write_text(content, encoding="utf-8")

    assert checkout_mode(hunts)() is want


def test_a_bad_mode_file_is_the_simple_schedule_and_is_logged_once_by_name(tmp_path):
    mode = checkout_mode(_checkout(tmp_path, "auto_level"))
    stored = tmp_path / "governance" / "settings" / "hunts.yaml"
    captured: list[str] = []
    handler = logger.add(captured.append, level="ERROR", format="{message} {extra}")
    try:
        assert mode() is ScheduleMode.AUTO_LEVEL
        stored.write_text("schedule_mode: sideways\n", encoding="utf-8")
        assert [mode(), mode()] == [ScheduleMode.SIMPLE] * 2
        stored.write_text("schedule_mode: [", encoding="utf-8")
        assert mode() is ScheduleMode.SIMPLE
    finally:
        logger.remove(handler)

    assert len(captured) == 2
    assert "governance/settings/hunts.yaml names schedule_mode 'sideways'" in captured[0]
    assert "governance/settings/hunts.yaml can't be read" in captured[1]


@pytest.mark.parametrize("hunt_dir", ["", "/srv/hunts", "/srv/config/rules"])
def test_a_hunt_directory_outside_a_deploy_repo_is_the_simple_schedule(hunt_dir):
    assert checkout_mode(hunt_dir)() is ScheduleMode.SIMPLE


def test_the_leveller_follows_the_mode_file_and_moves_the_schedule_back(tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "ensure_schedule_schema", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "publish_hunt_schedule", _publish_recorder(published := []))
    hunts = _checkout(tmp_path, None)
    mode = checkout_mode(hunts)
    publisher = cli._SchedulePublisher("ch", "dfe", _settings(hunts), mode())
    smoother = object()
    metrics = _Metrics()
    leveller = cli._Leveller(mode, smoother, publisher, metrics)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    publisher.publish({})

    assert leveller() is None
    _checkout(tmp_path, "auto_level")
    assert leveller() is smoother
    assert leveller() is smoother
    _checkout(tmp_path, "simple")
    assert leveller() is None

    assert metrics.smoothing == [False, True, False]
    # The build's publish, then one per change the leveller saw.
    assert published == [
        ScheduleMode.SIMPLE,
        ScheduleMode.SIMPLE,
        ScheduleMode.AUTO_LEVEL,
        ScheduleMode.SIMPLE,
    ]


def _swap_checkout_away(checkout):
    checkout.rename(checkout.with_name("swapped"))


def _refuse_the_read(checkout):
    stored = checkout / "governance" / "settings" / "hunts.yaml"
    stored.rename(stored.with_name("moved.yaml"))
    stored.mkdir()


@pytest.mark.parametrize("lose", [_swap_checkout_away, _refuse_the_read])
def test_settings_that_cannot_be_reached_are_kept_as_last_read(tmp_path, lose):
    checkout = tmp_path / "checkout"
    mode = checkout_mode(_checkout(checkout, "auto_level"))
    assert mode() is ScheduleMode.AUTO_LEVEL

    lose(checkout)

    assert mode() is ScheduleMode.AUTO_LEVEL
    stored = read_settings(checkout)
    assert stored.mode is ScheduleMode.AUTO_LEVEL
    if lose is _refuse_the_read:
        assert stored.error == "governance/settings/hunts.yaml can't be read: Is a directory"
    else:
        assert stored.error is None


def test_a_switch_publishes_the_mode_the_leveller_acts_on(monkeypatch):
    """One read a tick: a second would see the next value and publish another mode."""
    monkeypatch.setattr(cli, "publish_hunt_schedule", _publish_recorder(published := []))
    modes = iter([ScheduleMode.SIMPLE, ScheduleMode.AUTO_LEVEL])
    publisher = cli._SchedulePublisher("ch", "dfe", _settings(), ScheduleMode.AUTO_LEVEL)
    publisher.publish({})
    smoother = object()
    leveller = cli._Leveller(lambda: next(modes), smoother, publisher, _Metrics())  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    assert leveller() is None
    assert leveller() is smoother
    assert published == [ScheduleMode.AUTO_LEVEL, ScheduleMode.SIMPLE, ScheduleMode.AUTO_LEVEL]


def test_a_switch_publish_that_fails_for_any_reason_is_owed_not_fatal(monkeypatch):
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    modes: list[ScheduleMode] = []
    answers: list[Exception | None] = [None, ValueError("table is read only"), None]

    def _publish(_ch, _db, specs, _settings, *, mode) -> int:
        modes.append(mode)
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return len(specs)

    monkeypatch.setattr(cli, "publish_hunt_schedule", _publish)
    publisher = cli._SchedulePublisher("ch", "dfe", _settings(), ScheduleMode.SIMPLE)
    publisher.publish({"h": spec})

    publisher.republish(ScheduleMode.AUTO_LEVEL)
    publisher.retry()

    assert modes == [ScheduleMode.SIMPLE, ScheduleMode.AUTO_LEVEL, ScheduleMode.AUTO_LEVEL]


def _publish_recorder(published: list):
    def _publish(*_args, mode: ScheduleMode) -> int:
        published.append(mode)
        return 0

    return _publish


@pytest.mark.parametrize(
    ("mode", "written"),
    [
        pytest.param(None, [["h", 600, phase_offset("h", 600), 1]], id="simple_resets_to_hash"),
        pytest.param("auto_level", [], id="levelled_keeps_learned_and_writes_nothing"),
    ],
)
def test_materialise_keeps_a_learned_offset_only_with_the_leveller(
    setup_calls, monkeypatch, tmp_path, mode, written
):
    learned = phase_offset("h", 600) + 7
    client = _ScheduleClient([("h", 600, learned)])
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    hunts = _checkout(tmp_path, mode)
    monkeypatch.setattr(cli, "load_settings", lambda: _settings(hunts))
    monkeypatch.setattr(cli, "_build_ch", lambda _settings: (client, "dfe"))
    monkeypatch.setattr(cli, "load_specs", lambda *_args, **_kwargs: {"h": spec})
    monkeypatch.setattr(schedule, "ensure_schedule_schema", lambda *_args, **_kwargs: None)

    result = runner.invoke(cli.app, ["materialise"])

    assert result.exit_code == 0, result.output
    assert client.inserted == written


@pytest.fixture
def run_events(monkeypatch) -> list[str]:
    """Wire ``run`` to fakes past its connect, recording each runner tick in order."""
    events: list[str] = []

    class _Runner:
        next_hunt = ""

        def __init__(self, *_args, leveller, **_kwargs) -> None:
            assert isinstance(leveller, cli._Leveller)

        def tick(self, _now: int) -> int:
            events.append("tick")
            if events.count("tick") == 4:
                raise _Ran
            return 0

    settings = DFESettings(env="test", hunts=HuntsSettings(lookup_databases=["intel"]))
    monkeypatch.setattr(cli, "init_scalo_logger", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli.runner_metrics, "create", _Metrics)
    monkeypatch.setattr(cli, "publish_hunt_schedule", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(cli, "connect_when_available", lambda *_args, **_kwargs: ("ch", "coord"))
    monkeypatch.setattr(cli, "HuntWorker", lambda *_args, **_kwargs: "worker")
    monkeypatch.setattr(cli, "load_specs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(cli, "HuntRunner", _Runner)
    monkeypatch.setattr(cli.signal, "signal", lambda *_args: None)
    return events


@pytest.mark.parametrize("listed", [True, False], ids=["hunts-listed", "hunts-unlistable"])
def test_a_lookup_table_turning_unsafe_stops_the_runner_at_its_next_reload(
    run_events, monkeypatch, listed
):
    def _load(*_args, **_kwargs) -> dict:
        if run_events and not listed:
            raise PermissionError("hunts can't be listed")
        return {}

    monkeypatch.setattr(cli, "load_specs", _load)

    def _refuse(client, databases) -> None:
        run_events.append(f"check {client} {','.join(databases)}")
        raise LookupDatabaseError("intel.sightings has an _org_id column")

    monkeypatch.setattr(cli, "refuse_tenant_lookups", _refuse)

    result = runner.invoke(cli.app, ["run", "--poll", "0", "--reload-every", "1"])

    assert isinstance(result.exception, LookupDatabaseError)
    assert run_events == ["tick", "check ch intel"]


def test_a_reload_check_clickhouse_cannot_answer_fires_nothing_until_it_passes(
    run_events, monkeypatch
):
    answers: list[Exception | None] = [ConnectionError("refused"), None, None, None]

    def _refuse(_client, _databases) -> None:
        answer = answers.pop(0)
        run_events.append("check" if answer is None else "check down")
        if answer is not None:
            raise answer

    monkeypatch.setattr(cli, "refuse_tenant_lookups", _refuse)

    result = runner.invoke(cli.app, ["run", "--poll", "0", "--reload-every", "1"])

    assert isinstance(result.exception, _Ran)
    assert run_events == ["tick", "check down", "check", "tick", "check", "tick", "check", "tick"]


@pytest.mark.parametrize("stored", ["simple", "auto_level"])
def test_the_runner_publishes_the_schedule_at_start_and_after_every_reload(
    run_events, monkeypatch, tmp_path, stored
):
    """Each publish carries the runner's specs and the stored mode, so a runner KEDA woke
    after a merged change publishes the new schedule as it starts."""
    published: list[object] = []
    hunts = _checkout(tmp_path, stored)
    monkeypatch.setattr(cli, "load_settings", lambda: _settings(hunts))
    loaded = {"h": HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])}
    monkeypatch.setattr(cli, "load_specs", lambda *_args, **_kwargs: loaded)
    monkeypatch.setattr(cli, "refuse_tenant_lookups", lambda *_args: None)
    monkeypatch.setattr(
        cli,
        "publish_hunt_schedule",
        lambda _ch, _db, specs, _settings, *, mode: published.append((specs, mode)) or 1,
    )

    result = runner.invoke(cli.app, ["run", "--poll", "0", "--reload-every", "1"])

    assert isinstance(result.exception, _Ran)
    # One build at start, then a reload before each of ticks 2, 3 and 4.
    assert published == [(loaded, ScheduleMode(stored))] * 4


def test_a_publish_clickhouse_cannot_answer_is_owed_and_lands_on_a_later_tick(monkeypatch):
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    attempts: list[Mapping[str, HuntSpec]] = []
    answers: list[Exception | None] = [ConnectionError("connection refused")] * 2 + [None]

    def _publish(_ch, _db, specs, _settings, *, mode) -> int:
        assert mode is ScheduleMode.SIMPLE
        attempts.append(specs)
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return len(specs)

    monkeypatch.setattr(cli, "publish_hunt_schedule", _publish)
    publisher = cli._SchedulePublisher("ch", "dfe", _settings(), ScheduleMode.SIMPLE)

    publisher.publish({"h": spec})
    publisher.retry()
    publisher.retry()
    publisher.retry()  # nothing is owed any more, so ClickHouse is not asked again

    assert attempts == [{"h": spec}] * 3


def test_a_newer_publish_replaces_the_one_still_owed(monkeypatch):
    first = {"a": HuntSpec(hunt_id="a", interval_seconds=600, queries=["SELECT 1"])}
    second = {"b": HuntSpec(hunt_id="b", interval_seconds=600, queries=["SELECT 1"])}
    published: list[Mapping[str, HuntSpec]] = []

    def _publish(_ch, _db, specs, _settings, *, mode) -> int:
        assert mode is ScheduleMode.SIMPLE
        published.append(specs)
        if len(published) == 1:
            raise ConnectionError("connection refused")
        return len(specs)

    monkeypatch.setattr(cli, "publish_hunt_schedule", _publish)
    publisher = cli._SchedulePublisher("ch", "dfe", _settings(), ScheduleMode.SIMPLE)

    publisher.publish(first)
    publisher.publish(second)

    assert published == [first, second]


def test_a_publish_failure_that_is_no_outage_stops_the_runner():
    class _Broken:
        def query(self, *_args, **_kwargs):
            raise ValueError("not a ClickHouse outage")

    publisher = cli._SchedulePublisher(_Broken(), "dfe", _settings(), ScheduleMode.SIMPLE)

    with pytest.raises(ValueError, match="not a ClickHouse outage"):
        publisher.publish({})


def test_the_notifier_reads_destinations_from_the_secrets_backend_alone(tmp_path):
    """The engine's metadata directory is not the runner's, so only the backend is shared."""
    from dfe_engine.hunts.alert import AlertDestination, AlertDestinationRegistry
    from dfe_engine.secrets import build_secrets

    secrets = SecretsSettings(provider="file", path=str(tmp_path / "secrets"))
    engine = AlertDestinationRegistry(
        secrets=build_secrets(secrets), directory=str(tmp_path / "engine-only")
    )
    engine.add(AlertDestination(name="ops", url="json://127.0.0.1:1/x"))
    engine.close()
    hunts = HuntsSettings(alert_channels=["json://g/x"])

    notifier = cli._match_notifier(SimpleNamespace(hunts=hunts, secrets=secrets))  # ty: ignore[invalid-argument-type]  # only .hunts and .secrets are read

    registry = notifier._registry
    assert registry is not None
    assert registry.resolve("ops") == "json://127.0.0.1:1/x"
    assert registry.list() == []
    assert notifier._global_channels == ["json://g/x"]
