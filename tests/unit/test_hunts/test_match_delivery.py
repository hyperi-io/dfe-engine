#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_match_delivery.py
#  Purpose:      A hunt fire that matched reaches its alert destination
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A fire that wrote rows sends one message to each destination the hunt names.

The end-to-end case runs the real chain: hunt YAML on disk -> ``load_specs`` -> a
runner tick -> the worker -> the destination registry -> Apprise -> an HTTP
listener standing in for the webhook. Only ClickHouse is faked, because the
delivery depends on the rows a fire reports and not on where they went.
"""

import json
import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from dfe_engine.hunts.alert import AlertDestination, AlertDestinationRegistry, AlertDispatcher
from dfe_engine.hunts.delivery import MatchNotifier
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import SecretsSettings

HUNT_YAML = """\
cron: "*/5 * * * *"
query: "INSERT INTO dfe.detection SELECT * FROM dfe.events WHERE {window}"
alerts:
  destinations:
    - ops-webhook
  triggers:
    - when: "result_count > 2"
"""


def _host_address() -> str:
    """The address this host routes from, found with a UDP connect that sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            pytest.skip("this host has no route off loopback")
        return probe.getsockname()[0]


class _Webhook:
    """Records every POST body it receives."""

    def __init__(self) -> None:
        self.bodies: list[dict] = []
        bodies = self.bodies

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                bodies.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        # The alert channel guard refuses loopback, so listen on the host's own address.
        host = _host_address()
        self._server = HTTPServer((host, 0), Handler)
        self.url = f"json://{host}:{self._server.server_port}/hook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _Webhook:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class _Summary:
    def __init__(self, written_rows: int) -> None:
        self.written_rows = written_rows


class _Ch:
    def __init__(self, written_rows: int) -> None:
        self._written_rows = written_rows

    def command(self, sql: str, settings: dict | None = None) -> _Summary:
        return _Summary(self._written_rows)


class _Coordinator:
    """Just enough of ChCoordinator for one tick of one hunt."""

    def __init__(self) -> None:
        self.watermark: int | None = None

    def get_watermark(self, hunt_id: str) -> int | None:
        return self.watermark

    def check_lease(self, hunt_id: str) -> None:
        pass

    def set_watermark(self, hunt_id: str, watermark: int) -> None:
        self.watermark = watermark

    def get_safe_horizon_mark(self, hunt_id: str, mark: str) -> int | None:
        return None

    def pin_first_fire(self, hunt_id: str, fire: int) -> int:
        return fire

    def set_safe_horizon_mark(self, hunt_id: str, mark: str, value: int) -> None:
        pass

    def record_run(self, hunt_id: str, fire: int, rows_written: int, **_extra: object) -> None:
        pass

    def heartbeat(self, now: int, poll_seconds: float) -> None:
        pass

    def active_count(self, now: int) -> int:
        return 0

    def pending_runs(self, now: int) -> dict[str, int]:
        return {}

    def auto_disabled_hunts(self) -> dict[str, str]:
        return {}

    def current_lease(self, hunt_id: str) -> None:
        return None

    def now(self) -> int:
        return 0

    def try_claim(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        return True

    def release(self, hunt_id: str, fire: int) -> None:
        pass

    @contextmanager
    def held(self, hunt_id: str, fire: int) -> Generator[None]:
        yield


def _hunts_dir(tmp_path: Path, yaml_text: str = HUNT_YAML) -> Path:
    hunt_dir = tmp_path / "hunts"
    hunt_dir.mkdir()
    (hunt_dir / "brute-force.yaml").write_text(yaml_text, encoding="utf-8")
    return hunt_dir


def _tick(tmp_path: Path, rows: int, webhook_url: str, yaml_text: str = HUNT_YAML) -> int:
    secrets = SecretsSettings(provider="file", path=str(tmp_path / "secrets"))
    engine = AlertDestinationRegistry(
        secrets=build_secrets(secrets), directory=str(tmp_path / "destinations")
    )
    engine.add(AlertDestination(name="ops-webhook", url=webhook_url))
    engine.close()
    # The runner's registry shares only the secrets backend with the engine's.
    runner_registry = AlertDestinationRegistry(secrets=build_secrets(secrets))
    specs = load_specs(_hunts_dir(tmp_path, yaml_text))
    coord = _Coordinator()
    worker = HuntWorker(
        _Ch(rows),
        coord,  # ty: ignore[invalid-argument-type]  # a stand-in carrying only the calls this path makes
        notifier=MatchNotifier(runner_registry),
    )
    runner = HuntRunner(coord, worker, specs)  # ty: ignore[invalid-argument-type]  # a stand-in carrying only the calls this path makes
    return runner.tick(now=1_000_000)


def test_a_match_lands_at_the_webhook_destination(tmp_path):
    with _Webhook() as hook:
        executed = _tick(tmp_path, rows=5, webhook_url=hook.url)

    assert executed == 1
    assert len(hook.bodies) == 1
    assert "brute-force" in hook.bodies[0]["title"]
    assert "5" in hook.bodies[0]["message"]


@pytest.mark.parametrize(
    ("rows", "yaml_text", "delivered"),
    [
        pytest.param(0, HUNT_YAML, 0, id="no-rows-no-message"),
        pytest.param(2, HUNT_YAML, 0, id="under-the-trigger-threshold"),
        pytest.param(
            4,
            HUNT_YAML.split("alerts:")[0],
            0,
            id="hunt-names-no-destination",
        ),
        pytest.param(
            4,
            HUNT_YAML.replace("- ops-webhook", "- no-such-destination"),
            0,
            id="unknown-destination",
        ),
        pytest.param(
            4,
            HUNT_YAML.replace("result_count > 2", "result_count > 3"),
            1,
            id="trigger-met",
        ),
    ],
)
def test_only_a_fire_that_meets_the_hunts_triggers_sends(tmp_path, rows, yaml_text, delivered):
    with _Webhook() as hook:
        _tick(tmp_path, rows=rows, webhook_url=hook.url, yaml_text=yaml_text)

    assert len(hook.bodies) == delivered


def test_a_stored_hunt_sends_to_its_own_channel(tmp_path):
    with _Webhook() as hook:
        own = HUNT_YAML.replace("destinations:\n    - ops-webhook", f"channels:\n    - {hook.url}")
        _tick(tmp_path, rows=5, webhook_url="json://127.0.0.1:1/unused", yaml_text=own)

    assert [body["title"] for body in hook.bodies] == ["DFE Hunt Alert: brute-force"]


@pytest.mark.parametrize(
    "alerts",
    [
        pytest.param({"channels": [{"url": "json://made-up-7731/x"}]}, id="mapping"),
        pytest.param({"channels": [["json://made-up-7731/x"]]}, id="nested_list"),
        pytest.param(
            {"channels": ["json://example.invalid/x"], "enabled": "json://made-up-7731/x"},
            id="in_the_wrong_field",
        ),
        pytest.param(
            {"channels": ["json://example.invalid/x"], "triggers": ["json://made-up-7731/x"]},
            id="as_a_trigger",
        ),
        pytest.param(
            {
                "channels": ["json://example.invalid/x"],
                "triggers": [{"when": "json://made-up-7731/x"}],
            },
            id="as_a_condition",
        ),
    ],
)
def test_a_malformed_channel_is_logged_with_no_address(audit_events, alerts):
    spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts=alerts)

    assert MatchNotifier().notify(spec, 3) is False
    assert MatchNotifier().notify_auto_disabled(spec, "resource_limit:241") is False

    logged = [e["event"] for e in audit_events if e.get("hunt_id") == "h"]
    assert logged == ["hunt alert delivery failed", "auto-disable alert delivery failed"]
    assert "made-up-7731" not in str(audit_events)


def test_a_destination_that_cannot_be_reached_does_not_fail_the_fire(tmp_path):
    spec = HuntSpec(
        hunt_id="brute-force",
        interval_seconds=300,
        queries=["INSERT INTO dfe.detection SELECT 1 WHERE {window}"],
        alerts={"channels": ["json://127.0.0.1:1/hook"]},
    )
    coord = _Coordinator()
    worker = HuntWorker(
        _Ch(3),
        coord,  # ty: ignore[invalid-argument-type]  # a stand-in carrying only the calls this path makes
        notifier=MatchNotifier(),
    )

    worker.run(spec, scheduled_start=600)

    assert coord.watermark is not None


def test_a_dispatcher_that_raises_is_contained():
    def explode(config):
        raise RuntimeError("apprise broke")

    spec = HuntSpec(
        hunt_id="h",
        interval_seconds=60,
        alerts={"channels": ["json://example.invalid/x"]},
    )

    assert MatchNotifier(dispatcher_factory=explode).notify(spec, 3) is False


def test_global_channels_alert_a_hunt_with_no_alerts_block():
    sent: list[tuple[str, str]] = []

    class _Dispatcher(AlertDispatcher):
        def _send(self, title: str, body: str) -> bool:
            sent.append((title, body))
            return True

    spec = HuntSpec(hunt_id="h", interval_seconds=60)
    notifier = MatchNotifier(
        global_channels=["json://example.invalid/x"], dispatcher_factory=_Dispatcher
    )

    assert notifier.notify(spec, 4) is True
    assert len(sent) == 1
    assert "h" in sent[0][0]
    assert "4" in sent[0][1]


def _compiled(rule_id: str, name: str, severity: str) -> HuntStatement:
    named = {"dfe_rule_name": name, "dfe_severity": severity}
    return HuntStatement(sql="SELECT 1 WHERE {window}", rule_id=rule_id, summary_params=named)


@pytest.mark.parametrize(
    ("matched", "want_lines", "want_severity"),
    [
        pytest.param(
            {"r1": 2, "r3": 1, "r2": 7},
            [
                "- critical: Sticky keys (1)",
                "- high: Event log cleared (7)",
                "- low: Odd logon (2)",
            ],
            "critical",
            id="the_most_severe_first",
        ),
        pytest.param({"gone": 3}, ["- gone (3)"], "", id="a_rule_no_longer_in_the_hunt"),
        pytest.param(
            {f"x{n:02}": 1 for n in range(13)},
            [*(f"- x{n:02} (1)" for n in range(10)), "and 3 more"],
            "",
            id="cut_past_ten",
        ),
        pytest.param({}, [], "", id="a_query_with_no_rules"),
    ],
)
def test_an_alert_names_each_rule_that_matched(matched, want_lines, want_severity):
    rules = [("r1", "Odd logon", "low"), ("r2", "Event log cleared", "high")]
    template = {"title_template": "{severity}|{hunt_name}"}
    with _Webhook() as hook:
        spec = HuntSpec(
            hunt_id="h",
            interval_seconds=60,
            customers=["acme"],
            queries=[_compiled(*rule) for rule in [*rules, ("r3", "Sticky keys", "critical")]],
            alerts={"channels": [hook.url], **template},
        )
        assert MatchNotifier().notify(spec, 10, matched) is True

    says = "Hunt **h** detected **10** result(s) for customer **acme**."
    assert hook.bodies[0]["title"] == f"{want_severity}|h"
    assert hook.bodies[0]["message"] == "\n\n".join(
        [says, *(["\n".join(want_lines)] * bool(want_lines))]
    )


@pytest.mark.parametrize(
    ("alerts", "channels", "want_sent"),
    [
        pytest.param({"channels": ["json://example.invalid/x"]}, [], True, id="hunt_destinations"),
        pytest.param({}, ["json://example.invalid/x"], True, id="global_channels"),
        pytest.param({}, [], False, id="nowhere_to_send"),
    ],
)
def test_an_auto_disable_alert_names_the_hunt_the_reason_and_the_clear(alerts, channels, want_sent):
    sent: list[tuple[str, str]] = []

    class _Dispatcher(AlertDispatcher):
        def _send(self, title: str, body: str) -> bool:
            sent.append((title, body))
            return True

    spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts=alerts)
    notifier = MatchNotifier(global_channels=channels, dispatcher_factory=_Dispatcher)

    assert notifier.notify_auto_disabled(spec, "resource_limit:241") is want_sent
    assert len(sent) == (1 if want_sent else 0)
    if want_sent:
        title, body = sent[0]
        assert "h" in title
        assert "resource_limit:241" in body
        assert "PUT /api/v1/hunts/h" in body
