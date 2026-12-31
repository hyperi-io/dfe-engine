#  Project:      dfe-engine
#  File:         tests/integration/test_feed_hunt_ch.py
#  Purpose:      A Sigma feed tried on stored events, and its generated hunt run by the runner
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pass counts on ClickHouse, holds the noisy org, and the runner obeys the hunt."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from dfe_engine.feeds import runner_trials
from dfe_engine.feeds.models import RuleTuning
from dfe_engine.feeds.rule_pass import PassState, Sources
from dfe_engine.feeds.runner_trials import RunnerTrials
from dfe_engine.feeds.trial import Condition
from dfe_engine.feeds.types import Bound, SourceView
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.schedule import current_fire
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.settings import FeedsSettings
from dfe_engine.sigma.feed_type import SIGMA, SigmaFeedType
from dfe_engine.source.models import SourceWriteRequest, source_from_write
from tests.support.feed_pass_lab import Lab

pytestmark = pytest.mark.integration

_RULE = """title: A hit
id: 0a1b2c3d-0000-4000-8000-000000000001
status: test
logsource:
    product: windows
detection:
    selection:
        EventKind: hit
    condition: selection
level: high
"""


def _land(
    client, db: str, kind: str, *, org: str, at: float, user: dict | None = None, **data: str
) -> UUID:
    when = datetime.fromtimestamp(at, UTC)
    event = uuid4()
    stored = {"winlog": {"event_data": {"EventKind": kind, **data}}, "user": user or {}}
    client.insert(
        f"{db}.main",
        [[when, when, org, event, json.dumps(stored)]],
        column_names=["_timestamp", "_timestamp_load", "_org_id", "_uuid", "_json"],
    )
    return event


def _view(client, db: str) -> SourceView:
    """The landing source, as a source that takes Windows rules."""
    write = SourceWriteRequest.model_validate(
        {
            "display_name": "Main",
            "match": {"field": "tags.collector.type", "value": "windows"},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "views": [{"standard": "sigma", "taxonomy": "windows"}],
        }
    )
    types = dict(
        client.query(
            "SELECT name, type FROM system.columns WHERE database = {db:String} AND table = 'main'",
            parameters={"db": db},
        ).result_rows
    )
    return SourceView(
        "main",
        db,
        "main",
        frozenset(types),
        source_from_write(write, source_name="main").to_yaml_dict(),
        types,
    )


def test_a_trial_reads_the_org_it_is_for_whatever_the_statement_asks(
    ch_client, hunt_client, dfe_db, monkeypatch
):
    yesterday = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday -= timedelta(days=1)
    for org in ("acme", "beta", "beta"):
        _land(ch_client, dfe_db, "hit", org=org, at=yesterday.timestamp())
    maps = FieldMapRegistry(field_maps_directory="")
    sigma = SigmaFeedType(field_maps=lambda: maps, default_standard=lambda: "ecs")
    view = _view(ch_client, dfe_db)
    bound = sigma.bind(_RULE, (), view)
    assert isinstance(bound, Bound)
    built = runner_trials._rule
    # A converter fault: the statement asks for beta's rows, which the rule matches.
    monkeypatch.setattr(
        runner_trials,
        "_rule",
        lambda *args: replace(built(*args), tenant_ids=("acme", "beta")),
    )
    trials = RunnerTrials(lambda: hunt_client, FeedsSettings)

    rules = {"v": Condition(bound.block, bound.where_clause)}
    counted = trials.count(rules, view, ["acme"], yesterday.date(), check=lambda: None)

    assert not counted.failed, counted.failed
    assert counted.matches == {"v": {"acme": 1}}


def test_an_edited_rule_is_counted_by_its_where_clause(ch_client, hunt_client, dfe_db):
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday = noon - timedelta(days=1)
    for org, kind in (("acme", "hit"), ("acme", "other"), ("beta", "other"), ("carl", "other")):
        _land(ch_client, dfe_db, kind, org=org, at=yesterday.timestamp())
    _land(ch_client, dfe_db, "other", org="acme", at=noon.timestamp() - 2 * 86400)
    maps = FieldMapRegistry(field_maps_directory="")
    sigma = SigmaFeedType(field_maps=lambda: maps, default_standard=lambda: "ecs")
    view = _view(ch_client, dfe_db)
    bound = sigma.bind(_RULE, (), view)
    assert isinstance(bound, Bound)
    edited = bound.where_clause.replace("hit", "other")
    assert edited != bound.where_clause
    rules = {
        "as_written": Condition(bound.block, bound.where_clause),
        "edited": Condition(bound.block, edited),
        "faulty": Condition(bound.block, "no_such_column = 1"),
    }

    counted = RunnerTrials(lambda: hunt_client, FeedsSettings).count(
        rules, view, ["acme", "beta"], yesterday.date(), check=lambda: None
    )

    assert counted.failed.keys() == {"faulty"}
    assert counted.failed["faulty"].keys() == {"acme", "beta"}
    assert counted.matches["as_written"] == {"acme": 1}
    assert counted.matches["edited"] == {"acme": 1, "beta": 1}


def test_an_org_over_the_limit_is_held_and_gets_no_detection(
    tmp_path: Path, ch_client, hunt_client, dfe_db
):
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    before = (noon - timedelta(days=2)).timestamp()
    _land(ch_client, dfe_db, "hit", org="acme", at=before)
    for _ in range(3):
        _land(ch_client, dfe_db, "hit", org="beta", at=before)
    maps = FieldMapRegistry(field_maps_directory="")
    sigma = SigmaFeedType(field_maps=lambda: maps, default_standard=lambda: "ecs")
    [item] = sigma.parse("hit.yml", _RULE)
    view = _view(ch_client, dfe_db)
    lab = Lab(tmp_path)
    lab.types = {SIGMA: sigma}
    lab.trials = RunnerTrials(lambda: hunt_client, FeedsSettings)
    lab.sources = lambda: Sources({"main": view}, {})
    lab.today = datetime.now(UTC).date()
    trial = {"days": 3, "max_a_day": 1}
    feed = {"type": SIGMA, "from": "git", "location": "https://x/r.git", "trial": trial}
    lab.put("feeds", "core", feed)
    held = {"title": item.title, "level": item.level, "body": item.body, "path": "a.yml"}
    lab.put("catalogue", f"core/{item.id}", {"id": item.id, **held})
    lab.put("rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["acme", "beta"]})

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    hunt = lab.crud.get("hunts", "feeds_main")
    [entry] = hunt["rules"]
    assert entry["held"] == {"beta": {"matches": 3}}

    seconds = 900
    fire = current_fire("feeds_main", seconds, int(time.time()))
    landed = [
        _land(ch_client, dfe_db, kind, org=org, at=fire - 120)
        for org, kind in (("acme", "hit"), ("beta", "hit"), ("acme", "miss"))
    ]
    config = Path(lab.crud.repo.path) / "config"
    specs = load_specs(
        config / "hunts",
        rules_dir=config / "rules",
        default_target=f"{dfe_db}.detection",
        default_database=dfe_db,
    )
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    runner = HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8)

    assert runner.tick(fire + 1) == 1

    rows = ch_client.query(
        f"SELECT hunt_name, _org_id, matched_uuid FROM `{dfe_db}`.detection"
    ).result_rows
    assert [tuple(row) for row in rows] == [("feeds_main", "acme", landed[0])]


@pytest.mark.parametrize(
    ("selection", "condition", "left_out"),
    [
        (None, "", set()),
        ({"TargetUserName": "svc_backup"}, "not selection", {"corp_svc", "other_svc"}),
        ({"User": "CORP\\svc_backup"}, "not selection", {"corp_svc"}),
        ({"User|endswith": "\\svc_backup"}, "not selection", {"corp_svc", "other_svc"}),
        ({"User|startswith": "corp\\"}, "not selection", {"corp_svc", "corp_alice"}),
        ({"User": "CORP\\svc_backup"}, "selection", {"corp_alice", "other_svc", "nobody"}),
    ],
    ids=["untuned", "a_name", "an_account", "a_name_in_any_domain", "a_domain", "no_other_account"],
)
def test_an_event_a_tuning_names_is_not_matched_and_the_next_one_is(
    ch_client,
    hunt_client,
    dfe_db,
    selection: dict[str, str] | None,
    condition: str,
    left_out: set[str],
):
    yesterday = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday -= timedelta(days=1)
    at = yesterday.timestamp()
    accounts = {
        "corp_svc": ("CORP", "svc_backup"),
        "corp_alice": ("CORP", "alice"),
        "other_svc": ("OTHER", "svc_backup"),
    }
    for org, (domain, name) in accounts.items():
        user = {"domain": domain, "name": name}
        # Each account has an event the rule itself doesn't match, so its one match is the other.
        for kind in ("hit", "other"):
            _land(ch_client, dfe_db, kind, org=org, at=at, user=user, TargetUserName=name)
    # The event with no account at all is one no tuning here names.
    _land(ch_client, dfe_db, "hit", org="nobody", at=at)
    orgs = {*accounts, "nobody"}
    maps = FieldMapRegistry(field_maps_directory="")
    sigma = SigmaFeedType(field_maps=lambda: maps, default_standard=lambda: "ecs")
    view = _view(ch_client, dfe_db)
    tunings = []
    if selection:
        doc = {
            "title": "Backup account",
            "logsource": {"product": "windows"},
            "filter": {"rules": "any", "selection": selection, "condition": condition},
        }
        tunings.append(RuleTuning.model_validate(doc).named("backup"))
    bound = sigma.bind(_RULE, tunings, view)
    assert isinstance(bound, Bound), bound

    counted = RunnerTrials(lambda: hunt_client, FeedsSettings).count(
        {"rule": Condition(bound.block, bound.where_clause)},
        view,
        sorted(orgs),
        yesterday.date(),
        check=lambda: None,
    )

    assert not counted.failed
    assert counted.matches["rule"] == dict.fromkeys(orgs - left_out, 1)
