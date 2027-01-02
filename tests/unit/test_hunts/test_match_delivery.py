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

import hashlib
import socket
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from dfe_engine.hunts.alert import AlertDestination, AlertDestinationRegistry, AlertDispatcher
from dfe_engine.hunts.delivery import MatchNotifier
from dfe_engine.hunts.hunt_config_registry import alert_destination_names_from_config
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement
from dfe_engine.hunts.run_alert import Miss, RunAlert
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import SecretsSettings
from tests.support.webhook import Webhook

HUNT_YAML = """\
cron: "*/5 * * * *"
query: "INSERT INTO dfe.detection SELECT * FROM dfe.events WHERE {window}"
alerts:
  destinations:
    - ops-webhook
  triggers:
    - when: "result_count > 2"
"""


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

    def record_alert(self, hunt_id: str, fire: int, alert: object) -> bool:
        return True

    def owed_alerts(self) -> list:
        return []

    def waiting_alert(self, hunt_id: str, fire: int) -> tuple[None, int]:
        return None, 0

    def now(self) -> int:
        return 0

    def try_claim(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        return True

    def release(self, hunt_id: str, fire: int) -> None:
        pass

    @contextmanager
    def held(self, hunt_id: str, fire: int) -> Generator[None]:
        yield


def _deliver(notifier: MatchNotifier, spec: HuntSpec, alert: RunAlert | None) -> list[Miss | None]:
    """Send *alert* to each destination owed it."""
    if alert is None:
        return []
    return [notifier.send(name, spec.alerts, alert.title, alert.body) for name in alert.owed]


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
    with Webhook() as hook:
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
    with Webhook() as hook:
        _tick(tmp_path, rows=rows, webhook_url=hook.url, yaml_text=yaml_text)

    assert len(hook.bodies) == delivered


def test_a_stored_hunt_sends_to_its_own_channel(tmp_path):
    with Webhook() as hook:
        own = HUNT_YAML.replace("destinations:\n    - ops-webhook", f"channels:\n    - {hook.url}")
        _tick(tmp_path, rows=5, webhook_url="json://127.0.0.1:1/unused", yaml_text=own)

    assert [body["title"] for body in hook.bodies] == ["DFE Hunt Alert: brute-force"]


_NOWHERE = [
    "hunt alerts resolve to no destination",
    "hunt auto-disabled with no alert destination",
]


@pytest.mark.parametrize(
    ("alerts", "want"),
    [
        pytest.param({"channels": [{"url": "json://made-up-7731/x"}]}, _NOWHERE, id="mapping"),
        pytest.param({"channels": [["json://made-up-7731/x"]]}, _NOWHERE, id="nested_list"),
        pytest.param(
            {"channels": ["json://example.invalid/x"], "enabled": "json://made-up-7731/x"},
            ["hunt alert not written"],
            id="in_the_wrong_field",
        ),
        pytest.param(
            {"channels": ["json://example.invalid/x"], "triggers": ["json://made-up-7731/x"]},
            ["hunt alert not written"],
            id="as_a_trigger",
        ),
        pytest.param(
            {
                "channels": ["json://example.invalid/x"],
                "triggers": [{"when": "json://made-up-7731/x"}],
            },
            ["hunt alert not written"],
            id="as_a_condition",
        ),
    ],
)
def test_a_malformed_channel_is_logged_with_no_address(audit_events, alerts, want):
    spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts=alerts)

    assert MatchNotifier().compose(spec, 3, None, 0) is None
    notice = MatchNotifier().compose_auto_disabled(spec, "resource_limit:241", 0)

    logged = [e["event"] for e in audit_events if e.get("hunt_id") == "h"]
    assert logged == want
    assert "made-up-7731" not in f"{audit_events} {notice}"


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

    alert = MatchNotifier().compose(spec, 3, None, 0)
    notifier = MatchNotifier(dispatcher_factory=explode)

    assert notifier.compose(spec, 3, None, 0) is None
    assert _deliver(notifier, spec, alert) == [Miss("did not take it")]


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

    assert _deliver(notifier, spec, notifier.compose(spec, 4, None, 0)) == [None]
    assert len(sent) == 1
    assert "h" in sent[0][0]
    assert "4" in sent[0][1]


_REMOVED_CHANNEL = "hunt channel 1 (00000000)"
_NOT_A_NAME = "json://example.invalid/z"
_LABEL = f"hunt destination 1 ({hashlib.sha256(_NOT_A_NAME.encode()).hexdigest()[:8]})"


@pytest.mark.parametrize(
    ("name", "alerts", "want"),
    [
        pytest.param(
            "late",
            {"destinations": ["late"]},
            Miss("was not found"),
            id="a_name_the_hunt_still_has_is_kept",
        ),
        pytest.param(
            "up", {}, Miss("is no longer on the hunt", gone=True), id="a_name_the_hunt_dropped"
        ),
        pytest.param("late", None, Miss("was not found"), id="a_name_with_the_hunt_unread"),
        pytest.param(
            "off",
            {"destinations": ["off"]},
            Miss("is disabled", gone=True),
            id="a_disabled_destination",
        ),
        pytest.param(
            _REMOVED_CHANNEL,
            {"channels": ["json://example.invalid/x"]},
            Miss("is no longer on the hunt", gone=True),
            id="a_removed_channel",
        ),
        pytest.param(
            _REMOVED_CHANNEL,
            None,
            Miss("could not be read"),
            id="a_channel_with_the_hunt_unread",
        ),
        pytest.param(
            _REMOVED_CHANNEL,
            {"channels": [None, 5]},
            Miss("is no longer on the hunt", gone=True),
            id="a_removed_channel_beside_some_that_are_not_text",
        ),
        pytest.param(
            _LABEL,
            {"destinations": ["up", _NOT_A_NAME]},
            Miss("was not found"),
            id="text_that_is_no_name_still_on_the_hunt",
        ),
        pytest.param(
            _LABEL,
            {"destinations": ["up"]},
            Miss("is no longer on the hunt", gone=True),
            id="text_that_is_no_name_taken_off",
        ),
        pytest.param(
            _LABEL, None, Miss("could not be read"), id="text_that_is_no_name_with_the_hunt_unread"
        ),
    ],
)
def test_a_destination_that_cannot_be_sent_to_is_kept_or_given_up(tmp_path, name, alerts, want):
    secrets = SecretsSettings(provider="file", path=str(tmp_path / "secrets"))
    registry = AlertDestinationRegistry(secrets=build_secrets(secrets))
    registry.add(AlertDestination(name="off", url="json://example.invalid/x", enabled=False))
    registry.add(AlertDestination(name="up", url="json://example.invalid/y"))

    assert MatchNotifier(registry).send(name, alerts, "title", "body") == want


@pytest.mark.parametrize("name", ["up", _NOT_A_NAME])
def test_text_in_place_of_the_destinations_is_a_list_of_it(name):
    alerts = {"destinations": name}
    notifier = MatchNotifier(AlertDestinationRegistry())
    spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts=alerts)

    alert = notifier.compose(spec, 1, None, 0)

    assert alert is not None
    assert alert.owed == (name if name == "up" else _LABEL,)
    assert notifier.send(alert.owed[0], alerts, "title", "body") == Miss("was not found")
    assert alert_destination_names_from_config({"alerts": alerts}) == [name]


@pytest.mark.parametrize("channels", ["json://made-up-7731/x", 5])
def test_channels_that_are_no_list_leave_the_named_destinations_the_alert(audit_events, channels):
    registry = AlertDestinationRegistry()
    registry.add(AlertDestination(name="up", url="json://example.invalid/y"))
    alerts = {"destinations": ["up"], "channels": channels}
    spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts=alerts)
    notifier = MatchNotifier(registry)

    alert = notifier.compose(spec, 1, None, 0)

    assert alert is not None
    assert alert.owed == ("up",)
    gone = Miss("is no longer on the hunt", gone=True)
    assert notifier.unsendable(_REMOVED_CHANNEL, alerts) == gone
    said = [e for e in audit_events if e["event"] == "alert channels are not a list"]
    assert len(said) == 2
    assert "made-up-7731" not in str(audit_events)


def test_an_alert_is_owed_by_name_or_by_place_and_digest(tmp_path):
    secrets = SecretsSettings(provider="file", path=str(tmp_path / "secrets"))
    registry = AlertDestinationRegistry(secrets=build_secrets(secrets))
    registry.add(AlertDestination(name="up", url="json://example.invalid/y"))
    url = "json://example.invalid/x"
    alerts = {"destinations": [_NOT_A_NAME, "up", "up", _NOT_A_NAME], "channels": [None, 5, url]}
    spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts=alerts)

    alert = MatchNotifier(registry).compose(spec, 1, None, 0)

    assert alert is not None
    channel = f"hunt channel 3 ({hashlib.sha256(url.encode()).hexdigest()[:8]})"
    assert alert.owed == (_LABEL, "up", channel)


@pytest.mark.parametrize(
    ("misses", "untried", "now", "want"),
    [
        pytest.param({}, (), 50, ("sent", (), ""), id="all_took_it"),
        pytest.param({"a": Miss("x")}, (), 50, ("waiting", ("a",), "a x"), id="one_missed_it"),
        pytest.param({"a": Miss("x")}, (), 100, ("failed", (), "a x"), id="past_the_limit"),
        pytest.param(
            {"a": Miss("x")}, ("b",), 50, ("waiting", ("b", "a"), "a x"), id="the_untried_go_first"
        ),
        pytest.param(
            {"a": Miss("x")}, ("b",), 100, ("waiting", ("b",), "a x"), id="only_the_untried_go_on"
        ),
        pytest.param({}, ("b",), 100, ("waiting", ("b",), "a was down"), id="why_it_waited_stays"),
    ],
)
def test_a_try_leaves_an_alert_sent_waiting_or_failed(misses, untried, now, want):
    alert = RunAlert("t", "b", ("a", "b"), since=0, next_try=0, error="a was down")

    left = alert.ended(misses, now, 100, untried)

    assert (left.status, left.owed, left.error) == want


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        pytest.param("closed", Miss("did not answer", down=True), id="a_closed_port"),
        pytest.param("silent", Miss("did not answer", down=True), id="it_never_answers"),
        pytest.param(503, Miss("answered 503", down=True), id="a_server_fault"),
        pytest.param(429, Miss("answered 429", down=True), id="too_many_requests"),
        pytest.param(400, Miss("answered 400"), id="it_turned_the_message_away"),
        pytest.param(200, None, id="it_took_it"),
    ],
)
def test_only_no_answer_a_5xx_or_a_429_says_a_destination_is_down(answer, want):
    with Webhook() as hook, socket.socket() as listener:
        url = hook.url
        if isinstance(answer, int):
            hook.status = answer
        else:
            # Bound and never accepted: silent once it listens, refused until then.
            listener.bind((hook.host, 0))
            if answer == "silent":
                listener.listen()
            url = f"json://{hook.host}:{listener.getsockname()[1]}/hook?rto=0.2"
        spec = HuntSpec(hunt_id="h", interval_seconds=60, alerts={"channels": [url]})
        notifier = MatchNotifier()

        assert _deliver(notifier, spec, notifier.compose(spec, 1, None, 0)) == [want]


@pytest.mark.parametrize(
    ("tries", "want_bodies", "want_cut"),
    [
        pytest.param(2, ["m0", "m1"], "", id="both_are_told"),
        pytest.param(10, [f"m{n}" for n in range(10)], "", id="as_many_as_a_message_names"),
        pytest.param(
            500,
            [f"m{n}" for n in range(10)],
            "and 490 more from later tries of this run",
            id="a_fire_that_keeps_failing",
        ),
    ],
)
def test_a_fire_run_again_joins_one_message_that_stops_growing(tries, want_bodies, want_cut):
    def message(n: int, **kwargs) -> RunAlert:
        return RunAlert(f"t{n}", f"m{n}", ("ops",), since=n * 600, next_try=n * 600, **kwargs)

    alert = message(0)
    for n in range(1, tries):
        # Each try reads the waiting alert back off the run row.
        columns = alert.columns()
        kept = RunAlert.waiting(0, "", str(columns["alert_owed"]))
        alert = kept.joined(message(n))

    assert alert.text.split("\n\n") == [*want_bodies, *([want_cut] if want_cut else [])]
    assert alert.title.count(";") == len(want_bodies) - 1
    assert alert.since == 0

    stopped = alert.joined(message(tries, notice=True))
    assert f"m{tries}" in stopped.text
    assert f"t{tries}" in stopped.title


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
    with Webhook() as hook:
        spec = HuntSpec(
            hunt_id="h",
            interval_seconds=60,
            customers=["acme"],
            queries=[_compiled(*rule) for rule in [*rules, ("r3", "Sticky keys", "critical")]],
            alerts={"channels": [hook.url], **template},
        )
        notifier = MatchNotifier()
        assert _deliver(notifier, spec, notifier.compose(spec, 10, matched, 0)) == [None]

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

    alert = notifier.compose_auto_disabled(spec, "resource_limit:241", 0)

    assert _deliver(notifier, spec, alert) == ([None] if want_sent else [])
    assert len(sent) == (1 if want_sent else 0)
    if want_sent:
        title, body = sent[0]
        assert "h" in title
        assert "resource_limit:241" in body
        assert "PUT /api/v1/hunts/h" in body
