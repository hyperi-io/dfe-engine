#  Project:      dfe-engine
#  File:         tests/integration/test_hunt_rules_compile.py
#  Purpose:      A hunt created through the API detects, on real ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A rule and a hunt made the way the API makes them land rows in dfe.detection.

This is #272's done-when stated as something you can run. Both files on disk come
from the models the API writes them with -- ``Rule`` through the ``RuleRegistry``,
the hunt through ``HuntCreateRequest.to_config_dict`` -- so nothing here is shaped
to suit the runner. Nobody hand-edits the YAML: the loader compiles the hunt's rule
names into its SQL, the worker substitutes the window, and the detection row is the
proof it ran.

The tables are the REAL landing (``main``) and detection built from the core specs, so the
window arithmetic meets the common header's DateTime64(3) ``_timestamp_load``
rather than an integer column chosen to make the test pass.

Deterministic: the fire time is computed from the hunt's own phase offset, and one
of the two source rows sits outside the window, so the single detection row pins
the window as well as the compile.
"""

import time
import uuid

from common.hunt_files import write_hunt, write_rule

from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.schedule import current_fire
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker

_INTERVAL = 60  # "* * * * *", the cron the API's own create form offers


def test_a_hunt_created_through_the_api_writes_detections(ch_client, dfe_db, tmp_path, hunt_client):
    hunt = f"api_hunt_{uuid.uuid4().hex[:8]}"
    rule_id = f"{hunt}_rule"
    marker = f"org-{uuid.uuid4().hex[:8]}"

    write_rule(tmp_path / "rules", rule_id, f"_org_id = '{marker}'")
    write_hunt(tmp_path / "hunts", hunt, rule_id, dfe_db, customers=[marker])

    fire = current_fire(hunt, _INTERVAL, int(time.time()))
    ch_client.command(
        f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id) VALUES "
        f"(toDateTime64({fire - 1}, 3), toDateTime64({fire - 1}, 3), '{marker}'), "
        f"(toDateTime64({fire - 2 * _INTERVAL}, 3), toDateTime64({fire}, 3), '{marker}')"
    )

    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    assert set(specs) == {hunt}
    assert specs[hunt].queries, "the hunt's rules compiled to nothing to run"

    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    runner = HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8)
    assert runner.tick(fire + 1) == 1
    assert coord.get_watermark(hunt) == fire

    rows = ch_client.query(
        "SELECT hunt_name, rule_id, rule_name, source_table, severity, "
        f"toUnixTimestamp(_timestamp), _org_id FROM `{dfe_db}`.detection "
        "WHERE hunt_name = {h:String}",
        parameters={"h": hunt},
    ).result_rows
    # One row: the [fire-60, fire) window took the recent row and left the older one,
    # which is in the table and outside the window.
    assert len(rows) == 1
    assert tuple(rows[0][:5]) == (hunt, rule_id, "Marked Org Activity", "main", "high")
    assert int(rows[0][5]) == fire - 1
    assert rows[0][6] == marker


def test_a_hunt_writes_only_the_matches_of_the_orgs_its_customers_name(
    ch_client, dfe_db, tmp_path, hunt_client
):
    """The rule matches every org's row, so only the hunt's customers fence what lands."""
    hunt = f"api_hunt_{uuid.uuid4().hex[:8]}"
    rule_id = f"{hunt}_rule"
    tag = uuid.uuid4().hex[:8]
    named, other = f"org-a-{tag}", f"org-b-{tag}"

    write_rule(tmp_path / "rules", rule_id, f"endsWith(_org_id, '{tag}')")
    write_hunt(tmp_path / "hunts", hunt, rule_id, dfe_db, customers=[named])

    fire = current_fire(hunt, _INTERVAL, int(time.time()))
    ch_client.command(
        f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id) VALUES "
        f"(toDateTime64({fire - 1}, 3), toDateTime64({fire - 1}, 3), '{named}'), "
        f"(toDateTime64({fire - 1}, 3), toDateTime64({fire - 1}, 3), '{other}')"
    )

    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    runner = HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8)
    assert runner.tick(fire + 1) == 1

    rows = ch_client.query(
        f"SELECT _org_id FROM `{dfe_db}`.detection WHERE hunt_name = {{h:String}}",
        parameters={"h": hunt},
    ).result_rows
    assert [row[0] for row in rows] == [named]


def test_a_hunt_for_an_org_with_tenant_ids_reads_those_ids_and_not_its_name(
    ch_client, dfe_db, tmp_path, hunt_client
):
    """The console names the org, and the API stores the tenant ids the org's rows carry."""
    hunt = f"api_hunt_{uuid.uuid4().hex[:8]}"
    rule_id = f"{hunt}_rule"
    tag = uuid.uuid4().hex[:8]
    org, first, second, other = f"acme-{tag}", f"t1-{tag}", f"t2-{tag}", f"globex-{tag}"

    write_rule(tmp_path / "rules", rule_id, f"endsWith(_org_id, '{tag}')")
    write_hunt(
        tmp_path / "hunts",
        hunt,
        rule_id,
        dfe_db,
        customers=[org],
        tenant_ids={org: [first, second]},
    )

    fire = current_fire(hunt, _INTERVAL, int(time.time()))
    values = ", ".join(
        f"(toDateTime64({fire - 1}, 3), toDateTime64({fire - 1}, 3), '{tenant}')"
        for tenant in (first, second, org, other)
    )
    ch_client.command(
        f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id) VALUES {values}"
    )

    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    runner = HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8)
    assert runner.tick(fire + 1) == 1

    rows = ch_client.query(
        f"SELECT _org_id FROM `{dfe_db}`.detection WHERE hunt_name = {{h:String}}",
        parameters={"h": hunt},
    ).result_rows
    assert sorted(row[0] for row in rows) == [first, second]


def test_one_customer_with_no_stored_tenant_ids_stops_the_whole_hunt(
    ch_client, dfe_db, tmp_path, hunt_client
):
    """Running the resolved org alone would move the watermark past the other org's window."""
    hunt = f"api_hunt_{uuid.uuid4().hex[:8]}"
    rule_id = f"{hunt}_rule"
    tag = uuid.uuid4().hex[:8]
    resolved, deleted = f"org-a-{tag}", f"org-b-{tag}"

    write_rule(tmp_path / "rules", rule_id, f"endsWith(_org_id, '{tag}')")
    write_hunt(
        tmp_path / "hunts",
        hunt,
        rule_id,
        dfe_db,
        customers=[resolved, deleted],
        tenant_ids={resolved: [resolved]},
    )

    fire = current_fire(hunt, _INTERVAL, int(time.time()))
    values = ", ".join(
        f"(toDateTime64({fire - 1}, 3), toDateTime64({fire - 1}, 3), '{tenant}')"
        for tenant in (resolved, deleted)
    )
    ch_client.command(
        f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id) VALUES {values}"
    )

    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    runner = HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8)
    runner.tick(fire + 1)

    rows = ch_client.query(
        f"SELECT count() FROM `{dfe_db}`.detection WHERE hunt_name = {{h:String}}",
        parameters={"h": hunt},
    ).result_rows
    assert rows[0][0] == 0
    assert coord.get_watermark(hunt) is None


def test_a_rule_name_with_a_quote_and_a_trailing_backslash_lands_verbatim(
    ch_client, dfe_db, tmp_path, hunt_client
):
    """The name is spliced into the INSERT as a literal, so it must survive ClickHouse's escapes."""
    hunt = f"api_hunt_{uuid.uuid4().hex[:8]}"
    rule_id = f"{hunt}_rule"
    marker = f"org-{uuid.uuid4().hex[:8]}"
    name = "Analyst's share C:\\Temp\\"

    write_rule(tmp_path / "rules", rule_id, f"_org_id = '{marker}'", name=name)
    write_hunt(tmp_path / "hunts", hunt, rule_id, dfe_db, customers=[marker])

    fire = current_fire(hunt, _INTERVAL, int(time.time()))
    ch_client.command(
        f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id) VALUES "
        f"(toDateTime64({fire - 1}, 3), toDateTime64({fire - 1}, 3), '{marker}')"
    )

    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    runner = HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8)
    assert runner.tick(fire + 1) == 1

    rows = ch_client.query(
        f"SELECT rule_name FROM `{dfe_db}`.detection WHERE hunt_name = {{h:String}}",
        parameters={"h": hunt},
    ).result_rows
    assert [row[0] for row in rows] == [name]
