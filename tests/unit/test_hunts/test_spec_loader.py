#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_spec_loader.py
#  Purpose:      Load hunt YAML defs -> HuntSpec (rate-only, skip anchored/bad)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""spec_loader turns gitops hunt YAML files into HuntSpec objects the runner ticks.

Real YAML files on disk (tmp_path), no mocks - the loader's job is exactly the
file->model translation, so the fixtures ARE the contract: the filename stem is the
hunt_id (never an in-file id), rate schedules resolve to interval_seconds, anchored
and malformed hunts are skipped per-file without sinking the rest of the load.
"""

import os
from pathlib import Path

import pytest
from common.hunt_files import resolved_customers, write_hunt, write_rule
from scalo.logger import logger

from dfe_engine.hunts import spec_loader
from dfe_engine.hunts.hunt_spec import HuntStatement
from dfe_engine.hunts.spec_loader import CheckoutMovingError, hunt_alerts, load_specs


def _write(hunt_dir: Path, name: str, body: str) -> None:
    """Write a hunt YAML file <name>.yaml into hunt_dir (created if needed)."""
    hunt_dir.mkdir(parents=True, exist_ok=True)
    (hunt_dir / f"{name}.yaml").write_text(body)


def test_rate_schedule_interval_duration(tmp_path: Path):
    _write(
        tmp_path,
        "brute_force",
        'schedule:\n  mode: rate\n  interval: "5m"\n',
    )
    specs = load_specs(tmp_path)
    assert set(specs) == {"brute_force"}
    assert specs["brute_force"].interval_seconds == 300


def test_legacy_flat_cron_string(tmp_path: Path):
    _write(tmp_path, "port_scan", 'cron: "*/10 * * * *"\n')
    specs = load_specs(tmp_path)
    assert specs["port_scan"].interval_seconds == 600


def test_legacy_cron_list_takes_min(tmp_path: Path):
    # Two schedules -> the runner must keep up with the TIGHTEST (2m == 120s).
    _write(
        tmp_path,
        "exfil",
        'cron:\n  - "*/10 * * * *"\n  - "*/2 * * * *"\n',
    )
    specs = load_specs(tmp_path)
    assert specs["exfil"].interval_seconds == 120


def test_anchored_schedule_is_skipped(tmp_path: Path):
    # anchored is recognised but not runnable in v1 -> absent from the result.
    _write(
        tmp_path,
        "weekly_report",
        'schedule:\n  mode: anchored\n  cron: "0 2 * * 0"\n',
    )
    specs = load_specs(tmp_path)
    assert "weekly_report" not in specs
    assert specs == {}


def test_malformed_hunt_skipped_but_sibling_loads(tmp_path: Path):
    # A bad interval must not sink the whole directory - skip is strictly per-file.
    _write(
        tmp_path,
        "broken",
        'schedule:\n  mode: rate\n  interval: "banana"\n',
    )
    _write(
        tmp_path,
        "good",
        'schedule:\n  mode: rate\n  interval: "5m"\n',
    )
    specs = load_specs(tmp_path)
    assert "broken" not in specs
    assert "good" in specs
    assert specs["good"].interval_seconds == 300


def test_a_hunt_file_that_cannot_be_read_is_unread_not_gone(tmp_path: Path):
    _write(tmp_path, "a", "cron: '*/5 * * * *'\nquery: SELECT 1 WHERE {window}\n")
    _write(tmp_path, "broken", "cron: [\n")
    (tmp_path / "locked.yaml").mkdir()  # there, and reading it raises OSError

    specs = load_specs(tmp_path)

    assert set(specs) == {"a"}
    assert specs.unread == {"locked"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory of any mode")
def test_a_hunts_directory_that_cannot_be_listed_fails_the_load(tmp_path: Path):
    hunts = tmp_path / "hunts"
    hunts.mkdir()
    _write(hunts, "a", "cron: '*/5 * * * *'\nquery: SELECT 1 WHERE {window}\n")
    hunts.chmod(0o100)

    try:
        with pytest.raises(PermissionError):
            load_specs(hunts)
    finally:
        hunts.chmod(0o700)


def test_zero_interval_is_skipped(tmp_path: Path):
    # A zero interval would divide-by-zero in the spread maths -> skip it.
    _write(
        tmp_path,
        "zero",
        'schedule:\n  mode: rate\n  interval: "0s"\n',
    )
    specs = load_specs(tmp_path)
    assert "zero" not in specs


def test_hunt_id_comes_from_filename_not_infile_field(tmp_path: Path):
    # The YAML carries a bogus id/name. Identity MUST be the filename stem.
    _write(
        tmp_path,
        "real_identity",
        'id: not_this\nname: also_not_this\nschedule:\n  mode: rate\n  interval: "5m"\n',
    )
    specs = load_specs(tmp_path)
    assert "real_identity" in specs
    assert "not_this" not in specs
    assert "also_not_this" not in specs
    assert specs["real_identity"].hunt_id == "real_identity"


def test_query_target_and_timestamp_fields_read(tmp_path: Path):
    _write(
        tmp_path,
        "detail",
        'schedule:\n  mode: rate\n  interval: "1m"\n'
        'query: "SELECT * FROM src WHERE ts > {window}"\n'
        'global_target_table_name: "dfe_hunts.results"\n'
        'timestamp_field: "event_time"\n',
    )
    spec = load_specs(tmp_path)["detail"]
    assert spec.queries == [HuntStatement(sql="SELECT * FROM src WHERE ts > {window}")]
    assert spec.target_table == "dfe_hunts.results"
    assert spec.timestamp_field == "event_time"


def test_timestamp_field_defaults_to_the_common_header_load_column(tmp_path: Path):
    _write(
        tmp_path,
        "defaults",
        'schedule:\n  mode: rate\n  interval: "1m"\n',
    )
    spec = load_specs(tmp_path)["defaults"]
    assert spec.timestamp_field == "_timestamp_load"
    assert spec.queries == []
    assert spec.target_table == ""


@pytest.mark.parametrize("key", ["timestamp_field", "checkpoint_timestamp_field"])
def test_a_hunt_whose_timestamp_field_is_not_a_column_is_not_loaded(tmp_path: Path, key):
    _write(
        tmp_path,
        "expression",
        f'schedule:\n  mode: rate\n  interval: "1m"\nquery: "SELECT 1"\n{key}: "lower(host)"\n',
    )

    assert load_specs(tmp_path) == {}


def test_checkpoint_timestamp_field_is_read_as_the_watermark_column(tmp_path: Path):
    # checkpoint_timestamp_field is the API's name for it and must be read.
    _write(
        tmp_path,
        "api_named",
        'schedule:\n  mode: rate\n  interval: "1m"\ncheckpoint_timestamp_field: "_timestamp"\n',
    )
    assert load_specs(tmp_path)["api_named"].timestamp_field == "_timestamp"


def test_missing_directory_returns_empty_dict(tmp_path: Path):
    missing = tmp_path / "does_not_exist"
    assert load_specs(missing) == {}


def test_a_hunt_the_api_writes_loads_with_a_query_to_run(tmp_path: Path):
    """The API's own hunt YAML loads into a spec that has SQL to execute.

    ``POST /api/v1/hunts`` writes ``rules`` -- rule names -- and ``POST
    /api/v1/rules`` writes the rule file each names. Both are built from the API's
    own models here, so this fails the day the compile path stops reaching the
    runner rather than the day someone notices detections stopped.
    """
    from dfe_engine.api.v1.hunts import HuntCreateRequest
    from dfe_engine.hunts.rule_model import Rule
    from dfe_engine.hunts.rule_registry import RuleRegistry
    from dfe_engine.yaml_utils import yaml_dump_string

    rules_dir = tmp_path / "rules"
    registry = RuleRegistry(rules_directory=rules_dir, writable=True, refresh_interval=0)
    try:
        registry.save(
            Rule(
                rule_id="some_rule",
                name="Certutil Abuse",
                severity="high",
                where_clause="process_name = 'certutil.exe'",
            )
        )
    finally:
        registry.close()

    body = HuntCreateRequest(
        name="api_hunt",
        cron="* * * * *",
        rules=["some_rule"],
        customers=["acme"],
        global_source_table_name="dfe.main",
        global_target_table_name="dfe.detection",
        checkpoint_timestamp_field="_timestamp_load",
    )
    # The API stores the tenant ids it resolved the customers to beside them.
    config = {**body.to_config_dict(hunt_name="api_hunt"), **resolved_customers("acme")}
    hunts_dir = tmp_path / "hunts"
    _write(hunts_dir, "api_hunt", yaml_dump_string(config))

    spec = load_specs(hunts_dir, rules_dir=rules_dir)["api_hunt"]
    assert spec.interval_seconds == 60  # the schedule survives
    assert len(spec.queries) == 1
    sql = spec.queries[0].sql
    assert sql.startswith("INSERT INTO `dfe`.`detection`")
    assert "FROM `dfe`.`main`" in sql
    assert "process_name = 'certutil.exe'" in sql
    assert "{window}" in sql  # the worker substitutes the incremental predicate
    assert "'some_rule' AS rule_id" in sql
    assert "'api_hunt' AS hunt_name" in sql
    assert "'high' AS severity" in sql
    # checkpoint_timestamp_field is the API's name for the watermark column, and it
    # now reaches the runner rather than being dropped for the loader's default.
    assert spec.timestamp_field == "_timestamp_load"


def test_a_compiled_rule_carries_the_cap_the_loader_was_given(tmp_path: Path):
    write_rule(tmp_path / "rules", "noisy_rule", "a = 1")
    write_hunt(tmp_path / "hunts", "noisy", "noisy_rule", "dfe")

    spec = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules", max_detections=40)["noisy"]

    assert [(s.rule_id, s.cap) for s in spec.queries] == [("noisy_rule", 40)]
    assert spec.queries[0].sql.endswith("\nLIMIT 40")


def test_a_direct_query_is_run_uncapped_and_the_load_says_so(tmp_path: Path):
    _write(
        tmp_path,
        "hand_written",
        'schedule:\n  mode: rate\n  interval: "1m"\n'
        'query: "INSERT INTO dfe.detection SELECT * FROM dfe.main WHERE {window}"\n',
    )
    captured: list = []
    handler_id = logger.add(captured.append, level="INFO")
    try:
        spec = load_specs(tmp_path, max_detections=40)["hand_written"]
    finally:
        logger.remove(handler_id)

    assert [(s.cap, s.count_sql, s.summary_sql) for s in spec.queries] == [(0, "", "")]
    assert "LIMIT" not in spec.queries[0].sql
    lines = [m for m in captured if "detection cap does not apply" in m]
    assert len(lines) == 1
    assert lines[0].record["extra"]["hunt_id"] == "hand_written"


_RATE = 'schedule:\n  mode: rate\n  interval: "1m"\n'
_QUERY = 'query: "INSERT INTO dfe.detection SELECT * FROM dfe.main WHERE {window}"\n'


def test_a_hunt_file_the_registry_cannot_name_is_skipped_and_logged(tmp_path: Path):
    for name in ("bad hunt", "a..b", "ok_hunt"):
        _write(tmp_path, name, _RATE + _QUERY)
    captured: list = []
    handler_id = logger.add(captured.append, level="WARNING")
    try:
        specs = load_specs(tmp_path)
    finally:
        logger.remove(handler_id)

    assert set(specs) == {"ok_hunt"}
    skipped = sorted(m.record["extra"]["hunt_id"] for m in captured if "skipping hunt" in m)
    assert skipped == ["a..b", "bad hunt"]


def test_the_runner_runs_only_the_hunts_the_registry_reads(tmp_path: Path):
    """A hunt file committed by hand under a name gitcrud refuses is invisible to the
    registry, so the org routes' tenant id check cannot see it either."""
    from dfe_engine.gitcrud import GitCrud, default_registry
    from dfe_engine.gitops.repo import GitopsRepo
    from dfe_engine.hunts.deploy_repo import DeployRepoStore
    from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry

    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    crud = GitCrud(repo, default_registry())
    stored = "customers: [gone]\ncustomer_tenant_ids: {gone: [t1]}\nrules: [certutil]\n"
    repo.publish(
        {f"config/hunts/{name}.yaml": _RATE + stored for name in ("bad hunt", "ok_hunt")},
        "hand-committed hunts",
    )
    registry = HuntConfigRegistry(
        deploy_repo=DeployRepoStore(crud, "hunts", environment="dev", mode="solo")
    )

    run = set(load_specs(tmp_path / "deploy" / "config" / "hunts"))
    read = {row["name"] for row in registry.list_hunts()}

    assert run == read == {"ok_hunt"}
    assert [h.hunt for h in registry.tenant_id_holders("newcorp", ["t1"])] == ["ok_hunt"]


def test_a_disabled_hunt_is_skipped_and_its_sibling_loads(tmp_path: Path):
    """``enabled: false`` keeps a hunt out of the runner's specs, and the default is on."""
    _write(tmp_path, "off", 'schedule:\n  mode: rate\n  interval: "5m"\nenabled: false\n')
    _write(tmp_path, "on", 'schedule:\n  mode: rate\n  interval: "5m"\n')
    specs = load_specs(tmp_path)
    assert set(specs) == {"on"}
    assert specs["on"].enabled is True


def test_a_hunt_whose_enabled_is_not_a_bool_is_skipped_not_fired(tmp_path: Path):
    """A quoted "false" must never load as an enabled hunt."""
    _write(tmp_path, "quoted", 'schedule:\n  mode: rate\n  interval: "5m"\nenabled: "false"\n')
    _write(tmp_path, "on", 'schedule:\n  mode: rate\n  interval: "5m"\n')
    assert set(load_specs(tmp_path)) == {"on"}


@pytest.mark.parametrize(
    ("body", "want"),
    [
        pytest.param(
            "alerts: {channels: [a]}\nenabled: false\n",
            {"channels": ["a"]},
            id="a_disabled_hunt_keeps_its_block",
        ),
        pytest.param("cron: x\n", {}, id="no_block"),
        pytest.param(None, None, id="a_deleted_hunt"),
    ],
)
def test_the_alerts_block_is_read_from_the_hunt_file(tmp_path: Path, body, want):
    if body is not None:
        _write(tmp_path, "h", body)

    assert hunt_alerts(tmp_path, "h") == want


@pytest.mark.parametrize("body", ["- a\n", "text\n", ""], ids=["a_list", "text", "empty"])
def test_a_hunt_file_that_is_no_mapping_is_unread_not_a_hunt_with_no_alerts(tmp_path: Path, body):
    _write(tmp_path, "h", body)

    with pytest.raises(ValueError, match=r"^the file of hunt h is not a mapping$"):
        hunt_alerts(tmp_path, "h")


@pytest.mark.parametrize(
    ("moves", "last", "want"),
    [
        pytest.param(1, "alerts: {channels: [b]}\n", {"channels": ["b"]}, id="it_moved_once"),
        pytest.param(1, None, None, id="the_hunt_went_with_the_move"),
        pytest.param(2, "alerts: {channels: [b]}\n", CheckoutMovingError, id="it_keeps_moving"),
    ],
)
def test_the_alerts_block_is_the_checkouts_the_link_ends_on(
    tmp_path: Path, monkeypatch, moves, last, want
):
    checkouts = [tmp_path / f"rev{n}" for n in range(3)]
    for checkout in checkouts:
        checkout.mkdir()
    _write(checkouts[0], "h", "alerts: {channels: [a]}\n")
    if last is not None:
        _write(checkouts[1], "h", last)
    link = tmp_path / "current"
    link.symlink_to(checkouts[0])
    read = spec_loader.yaml_load
    left = checkouts[1 : moves + 1]

    def moving(path: Path):
        if left:
            link.unlink()
            link.symlink_to(left.pop(0))
        return read(path)

    monkeypatch.setattr(spec_loader, "yaml_load", moving)

    if want is CheckoutMovingError:
        with pytest.raises(CheckoutMovingError):
            hunt_alerts(link, "h")
    else:
        assert hunt_alerts(link, "h") == want


@pytest.mark.parametrize(
    ("held", "hunts", "deleted"),
    [
        pytest.param("README.md", "config/hunts", True, id="git_dropped_the_last_hunts_directory"),
        pytest.param("", "config/hunts", False, id="an_emptied_checkout"),
        pytest.param(None, "config/hunts", False, id="no_checkout"),
        pytest.param("README.md", "moved", False, id="a_directory_outside_the_repo_layout"),
    ],
)
def test_a_missing_hunts_directory_is_a_deleted_hunt_only_in_a_whole_checkout(
    tmp_path: Path, held, hunts, deleted
):
    root = tmp_path / "rev"
    if held is not None:
        root.mkdir()
    if held:
        (root / held).write_text("held")

    if deleted:
        assert hunt_alerts(root / hunts, "h") is None
    else:
        with pytest.raises(CheckoutMovingError):
            hunt_alerts(root / hunts, "h")


@pytest.mark.parametrize(
    "unsearchable",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode"),
        ),
    ],
)
def test_a_hunt_file_that_cannot_be_opened_is_no_deleted_hunt(tmp_path: Path, unsearchable):
    hunts = tmp_path / "hunts"
    hunts.mkdir()
    if unsearchable:
        _write(hunts, "h", "alerts: {}\n")
        hunts.chmod(0o600)
    else:
        (hunts / "h.yaml").mkdir()

    try:
        with pytest.raises(OSError, match=r"directory|denied"):
            hunt_alerts(hunts, "h")
    finally:
        hunts.chmod(0o700)
