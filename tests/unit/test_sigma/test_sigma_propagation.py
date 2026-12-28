#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_sigma_propagation.py
#  Purpose:      Propagate selected sigma rules -> sigma-bound DFE rules + hunts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""SigmaPropagator: selected sigma rule -> DFE rule over the source's table -> hunt.

No mocks and no live ClickHouse: a real (no-remote) gitcrud sigma catalogue, a real
SourceRegistry / RuleRegistry / HuntConfigRegistry over tmp dirs, and the real
SqlBackend conversion. The generated WHERE clause is asserted as a string only.
"""

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitops.repo import GitopsRepo, GitopsUnavailableError
from dfe_engine.hunts.deploy_repo import DeployRepoStore, EditedMeanwhileError
from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.orgs.models import Org
from dfe_engine.sigma.bound_condition import from_yaml
from dfe_engine.sigma.catalog import (
    RULES_CLASS,
    SigmaCatalogStore,
    SigmaSelectionStore,
    sigma_registry,
)
from dfe_engine.sigma.propagation import (
    PropagationError,
    SigmaPropagator,
    binding_rule_id,
    sigma_hunt_name,
    sigma_level,
)
from dfe_engine.sigma.providers import parse_sigma_yaml
from dfe_engine.sigma.source_mapper import SigmaSourceMapper
from dfe_engine.source.registry import SourceRegistry
from dfe_engine.yaml_utils import yaml_load_string
from tests.support.present import present

_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"
_LATER = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
COLUMNS = {
    "process_executable": "String",
    "event_code": "UInt32",
    "process_command_line": "String",
    "winlog_channel": "String",
}


def _rule_yaml(rule_id: str = _ID, level: str = "high", modified: str = "2023-05-01") -> str:
    return f"""
title: Suspicious Certutil
id: {rule_id}
status: experimental
author: A. Writer
tags:
    - attack.t1003
logsource:
    category: process_creation
    product: windows
detection:
    selection:
        Image|endswith: \\certutil.exe
    condition: selection
level: {level}
date: 2022-01-01
modified: {modified}
"""


@pytest.fixture
def env(tmp_path):
    """Real stores over tmp dirs (gitcrud catalogue + directory-backed registries)."""
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    gc = GitCrud(repo, default_registry())
    catalog = SigmaCatalogStore(gc)
    selection = SigmaSelectionStore(gc)
    sources = SourceRegistry(sources_directory=str(tmp_path / "sources"), refresh_interval=0)
    rules = RuleRegistry(rules_directory=str(tmp_path / "rules"), refresh_interval=0)
    hunts = HuntConfigRegistry(hunts_directory=str(tmp_path / "hunts"), refresh_interval=0)
    return SimpleNamespace(
        gc=gc, catalog=catalog, selection=selection, sources=sources, rules=rules, hunts=hunts
    )


SIGMA_VIEW = {"standard": "sigma", "taxonomy": "windows"}


def _add_windows_source(
    env, name: str = "windows-audit", views: Sequence[dict] = (SIGMA_VIEW,)
) -> None:
    env.sources.save_source(
        {
            "source": name,
            "enabled": True,
            "match": {"field": "tags.collector.type", "value": name},
            "schema": {"engine": "MergeTree"},
            "views": list(views),
        }
    )


def _import_and_select(env, yaml_text: str, rule_id: str) -> None:
    docs, _ = parse_sigma_yaml(yaml_text, origin="file")
    env.catalog.import_docs(docs, actor="tester", source="file")
    env.selection.select(rule_id, actor="tester")


def _propagator(
    env, orgs: list | None = None, columns: dict[str, str] | None = None
) -> SigmaPropagator:
    return SigmaPropagator(
        catalog=env.catalog,
        selection=env.selection,
        source_mapper=SigmaSourceMapper(
            env.sources,
            FieldMapRegistry(""),
            default_standard="ecs",
            column_types=lambda _source: COLUMNS if columns is None else columns,
        ),
        rule_registry=env.rules,
        hunt_registry=env.hunts,
        actor="tester",
        database="dfe",
        orgs=orgs,
    )


def test_a_field_the_source_lacks_is_named_on_the_binding(env):
    _add_windows_source(env)
    partial = _rule_yaml().replace(
        "condition: selection", "other:\n        User: x\n    condition: selection or other"
    )
    _import_and_select(env, partial, _ID)

    propagator = _propagator(env)
    propagator.propagate()

    [binding] = propagator.list_bindings()
    assert binding["missing_fields"] == ["user.name"]


def test_a_rule_follows_the_standard_its_source_names(env):
    _add_windows_source(env, views=[SIGMA_VIEW | {"rule_standard": "sigma"}])
    _import_and_select(env, _rule_yaml(), _ID)

    columns = dict.fromkeys(("Image", "Channel", "EventID"), "String")
    report = _propagator(env, columns=columns).propagate()

    [created] = report.created
    where = env.rules.get(created).where_clause
    assert "lower(`Image`) LIKE" in where
    assert "`EventID` = '4688'" in where


def test_a_rule_whose_logsource_is_no_mapping_reaches_no_source(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    rule = env.catalog.get_rule(_ID)["rule"] | {"logsource": "windows"}
    env.catalog.edit_rule(_ID, rule, actor="tester")

    assert _propagator(env).propagate().skipped_no_source == [_unsourced("windows")]


def _unsourced(logsource: object) -> dict:
    return {"sigma_rule_id": _ID, "logsource": logsource, "reason": "no source declares it"}


@pytest.mark.parametrize(
    ("view", "takes"),
    [
        ({"category": "process_creation"}, True),
        ({"log_sources": [{"category": "Process_Creation", "where": []}]}, True),
        ({"category": "webserver"}, False),
        ({}, False),
    ],
    ids=["declares_it", "has_an_entry_for_it", "declares_another", "declares_nothing"],
)
def test_a_rule_naming_no_product_goes_to_the_sources_declaring_its_log_source(env, view, takes):
    _add_windows_source(env, views=[SIGMA_VIEW | {"rule_standard": "sigma"} | view])
    text = _rule_yaml().replace("    product: windows\n", "")
    assert "product:" not in text
    _import_and_select(env, text, _ID)

    columns = dict.fromkeys(("Image", "Channel", "EventID"), "String")
    report = _propagator(env, columns=columns).propagate()

    assert report.created == ([binding_rule_id(_ID, "windows-audit")] if takes else [])
    skipped = [] if takes else [_unsourced({"category": "process_creation"})]
    assert (report.skipped_no_source, report.failed) == (skipped, [])


def test_a_rule_no_field_of_the_source_answers_fails_for_that_source(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)

    columns = {name: kind for name, kind in COLUMNS.items() if name != "process_executable"}
    report = _propagator(env, columns=columns).propagate()

    assert report.failed == [
        {
            "sigma_rule_id": _ID,
            "source": "windows-audit",
            "error": "the source has no field for process.executable",
        }
    ]
    assert not report.created


@pytest.mark.parametrize(
    ("category", "columns", "error"),
    [
        (
            "file_access",
            COLUMNS,
            "no log source entry for category 'file_access'; "
            "the rule says it needs: Audit object access",
        ),
        (
            "process_creation",
            {"process_executable": "String"},
            "the source has no field event.code, winlog.channel, which tells category "
            "'process_creation' apart; the rule says it needs: Audit object access",
        ),
    ],
)
def test_a_log_source_the_source_cant_tell_is_refused_by_name(env, category, columns, error):
    _add_windows_source(env)
    needs = f"category: {category}\n    definition: 'Audit object\n        access'"
    text = _rule_yaml().replace("category: process_creation", needs)
    _import_and_select(env, text, _ID)

    report = _propagator(env, columns=columns).propagate()

    assert [each["error"] for each in report.failed] == [error]
    assert not report.created


@pytest.mark.parametrize(
    "view",
    [
        {"log_sources": [{"category": "process_creation", "where": []}]},
        {"category": "process_creation"},
    ],
    ids=["an_entry", "a_declared_category"],
)
def test_a_source_of_one_event_type_pays_for_no_log_source_test(env, view):
    _add_windows_source(env, views=[SIGMA_VIEW | view])
    _import_and_select(env, _rule_yaml(), _ID)

    report = _propagator(env, columns={"process_executable": "String"}).propagate()

    [rid] = report.created
    where = env.rules.get(rid).where_clause
    assert where == "ifNull(lower(`process_executable`) LIKE '%\\\\\\\\certutil.exe', 0)"


def test_binding_rule_id_is_deterministic_and_source_scoped():
    a = binding_rule_id(_ID, "windows-audit")
    assert a == binding_rule_id(_ID, "windows-audit")  # deterministic
    assert a != binding_rule_id(_ID, "linux-syslog")  # source-scoped
    assert "-" not in a.removeprefix("sigma_windows-audit_")  # uuid hyphens stripped


def test_sigma_level_maps_informational_to_low():
    assert sigma_level({"level": "informational"}) == "low"
    assert sigma_level({"level": "critical"}) == "critical"
    assert sigma_level({}) == "medium"


# -- Task A: rule generation over the source's table ----


def test_propagate_creates_a_binding_over_the_sources_table(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)

    report = _propagator(env).propagate()
    rid = binding_rule_id(_ID, "windows-audit")
    assert report.created == [rid]
    assert report.total_selected == 1

    rule = env.rules.get(rid)
    assert rule.source_db == "dfe"
    assert rule.source_table == "windows-audit"
    assert rule.source == "windows-audit"
    assert "lower(`process_executable`) LIKE" in rule.where_clause
    assert "lower(`winlog_channel`) = 'security'" in rule.where_clause
    assert "`event_code`) = '4688'" in rule.where_clause
    assert rule.sigma_rule_id == _ID
    assert rule.severity == "high"
    assert rule.sigma_provenance["source"] == "windows-audit"
    assert rule.sigma_provenance["upstream_modified"] == "2023-05-01"
    assert rule.sigma_provenance["generated_hash"]
    assert rule.origin == {"author": "A. Writer", "tags": ["attack.t1003"]}
    assert from_yaml(rule.bound_condition, rule.where_clause) is not None


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        ({"title": "\ud83d"}, "no UTF-8 form"),
        ({"author": "{unseen}"}, "holds {unseen}"),
        ({"tags": ["attack." + "x" * 250]}, "its tag is 257 bytes, over 256"),
        ({"detection": "nested"}, "nested more than"),
    ],
)
def test_a_rule_no_detection_can_carry_is_named_and_the_rest_propagate(env, fields, says):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    doc = env.catalog.get_rule(_ID)
    rule = dict(doc["rule"])
    if fields.pop("detection", None):
        nested = "not (" * 60 + "selection" + ")" * 60
        rule["detection"] = {**rule["detection"], "condition": nested}
    title = fields.get("title", doc["title"])
    bad = doc | {"rule": rule | fields, "title": title}
    env.selection.select(_LATER, actor="tester")
    env.catalog.get_rule = lambda sigma_id: bad if sigma_id == _ID else doc

    report = _propagator(env).propagate()

    [failed] = report.failed
    assert (failed["sigma_rule_id"], says in failed["error"]) == (_ID, True)
    assert report.created == [binding_rule_id(_LATER, "windows-audit")]
    assert report.hunts_touched == [sigma_hunt_name("windows-audit")]


@pytest.mark.parametrize("held", ["a: [", "- a list", "rule: a word"])
def test_a_catalogue_file_that_cant_be_read_stops_no_other_rule(env, held):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    doc = env.catalog.get_rule(_ID)
    env.selection.select(_LATER, actor="tester")
    env.catalog.get_rule = lambda sigma_id: yaml_load_string(held) if sigma_id == _ID else doc
    propagator = _propagator(env)

    assert propagator.stored_hunts() == {}
    report = propagator.propagate()

    assert [failed["sigma_rule_id"] for failed in report.failed] == [_ID]
    assert report.created == [binding_rule_id(_LATER, "windows-audit")]


@pytest.mark.parametrize("held", ["a: [", "- a list", "provenance: a word"])
def test_a_binding_whose_catalogue_file_cant_be_read_is_listed(env, held):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    _propagator(env).propagate()
    env.catalog.get_rule = lambda _sigma_id: yaml_load_string(held)

    [binding] = _propagator(env).list_bindings()

    assert (binding["sigma_rule_id"], binding["drift"], binding["orphaned"]) == (_ID, True, False)


def test_a_hunt_given_a_rule_while_its_last_binding_goes_is_kept(env, monkeypatch):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    propagator = _propagator(env)
    propagator.propagate()
    name, rid = sigma_hunt_name("windows-audit"), binding_rule_id(_ID, "windows-audit")
    text, config = env.hunts.read(name)
    env.hunts.save(name, env.hunts.get(name) | {"rules": [{"rule_name": r} for r in (rid, "x")]})
    monkeypatch.setattr(env.hunts, "read", lambda _name: (text, config))

    with pytest.raises(EditedMeanwhileError):
        propagator.delete_binding(rid)

    assert [rule["rule_name"] for rule in env.hunts.get(name)["rules"]] == [rid, "x"]


def test_a_hunt_edited_while_a_binding_is_taken_out_keeps_the_edit(env, monkeypatch):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    propagator = _propagator(env)
    propagator.propagate()
    name, rid = sigma_hunt_name("windows-audit"), binding_rule_id(_ID, "windows-audit")
    env.hunts.save(name, env.hunts.get(name) | {"rules": [{"rule_name": r} for r in (rid, "x")]})
    text, config = env.hunts.read(name)
    env.hunts.save(name, env.hunts.get(name) | {"cron": "7 * * * *"})
    monkeypatch.setattr(env.hunts, "read", lambda _name: (text, config))

    with pytest.raises(EditedMeanwhileError):
        propagator.delete_binding(rid)

    assert env.hunts.get(name)["cron"] == "7 * * * *"
    assert env.rules.get(rid) is not None


def test_a_hunt_with_org_lists_takes_no_rule_from_propagation(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    name = sigma_hunt_name("windows-audit")
    stored = {"cron": "*/5 * * * *", "customers": ["acme"], "org_lists": {}, "rules": []}
    env.hunts.save(name, stored)

    report = _propagator(env).propagate()

    assert env.hunts.get(name)["rules"] == []
    assert any(name in said and "names no org list" in said for said in report.warnings)
    assert report.hunts_touched == []


def test_propagate_binds_one_rule_to_every_matching_source(env):
    _add_windows_source(env, "windows-audit")
    _add_windows_source(env, "windows-sysmon")
    _import_and_select(env, _rule_yaml(), _ID)

    report = _propagator(env).propagate()
    assert set(report.created) == {
        binding_rule_id(_ID, "windows-audit"),
        binding_rule_id(_ID, "windows-sysmon"),
    }
    assert set(report.hunts_touched) == {
        sigma_hunt_name("windows-audit"),
        sigma_hunt_name("windows-sysmon"),
    }


def test_deselect_then_repropagate_reports_stale_binding(env):
    # Deselecting a rule then re-propagating leaves its binding behind - the
    # propagate report must SURFACE it as stale (and list_bindings flag it) so the
    # operator knows to delete it, instead of it silently firing forever.
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()
    rid = binding_rule_id(_ID, "windows-audit")

    env.selection.deselect(_ID, actor="tester")
    report = prop.propagate()

    assert any(b["rule_id"] == rid for b in report.stale_bindings)
    summary = present(prop.get_binding(rid))
    assert summary["stale"] is True
    assert summary["selected"] is False
    assert summary["drift"] is True  # stale folds into drift for the review surface


def test_a_binding_that_now_fails_runs_on_and_is_listed_with_why(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    _propagator(env).propagate()
    rid = binding_rule_id(_ID, "windows-audit")
    before = env.rules.get(rid).where_clause

    columns = {name: kind for name, kind in COLUMNS.items() if name != "process_executable"}
    report = _propagator(env, columns=columns).propagate()

    [stale] = report.stale_bindings
    assert (stale["rule_id"], stale["source"]) == (rid, "windows-audit")
    assert stale["reason"] == f"the rule now fails: {report.failed[0]['error']}"
    assert env.rules.get(rid).where_clause == before


def test_the_title_a_binding_is_stored_under_is_the_one_checked(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    doc = env.catalog.get_rule(_ID)
    GitCrud(env.gc.repo, sigma_registry()).put(
        RULES_CLASS, _ID, doc | {"title": "In {window}"}, "tester", message="retitle"
    )

    report = _propagator(env).propagate()

    [failed] = report.failed
    assert "{window}" in failed["error"]
    assert not report.created


def test_propagate_skips_rule_with_no_matching_source(env):
    # source taxonomy 'linux' does not match the rule's product 'windows'
    env.sources.save_source(
        {
            "source": "linux-syslog",
            "enabled": True,
            "match": {"field": "tags.collector.type", "value": "linux-syslog"},
            "schema": {"engine": "MergeTree"},
            "views": [{"standard": "sigma", "taxonomy": "linux"}],
        }
    )
    _import_and_select(env, _rule_yaml(), _ID)

    report = _propagator(env).propagate()
    assert report.created == []
    assert report.skipped_no_source == [
        _unsourced({"category": "process_creation", "product": "windows"})
    ]


def test_propagate_records_failed_for_unconvertible_rule(env):
    _add_windows_source(env)
    # seed a catalogue doc with an unconvertible detection directly (bypasses the
    # import-time pySigma validation), then select it.
    raw = GitCrud(env.gc.repo, sigma_registry())
    raw.put(
        RULES_CLASS,
        _ID,
        {
            "id": _ID,
            "title": "Broken",
            "rule": {
                "title": "Broken",
                "id": _ID,
                "logsource": {"category": "process_creation", "product": "windows"},
                "detection": {"sel": {"EventID": 1}, "condition": "sel | count() > 5"},
            },
            "provenance": {"origin": "file", "upstream_modified": "2023-05-01"},
        },
        "tester",
        message="seed broken",
    )
    env.selection.select(_ID, actor="tester")

    report = _propagator(env).propagate()
    assert report.created == []
    assert len(report.failed) == 1
    assert report.failed[0]["sigma_rule_id"] == _ID


def _detection(selection: dict) -> dict:
    return {"detection": {"sel": selection, "condition": "sel"}}


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (_detection({"Image|re": "a(?!b)"}), "invalid perl operator"),
        (_detection({"Image|re|expand": "%admins%"}), "placeholder"),
        (_detection({"Image|contains": "{window}"}), "{window}"),
        (_detection({"Image": "{unseen}"}), "{unseen}"),
        (_detection({"Image": "{timestamp_condition}"}), "{timestamp_condition}"),
        ({"title": "In {window}"}, "{window}"),
        ({"logsource": {"product": 1}}, "logsource product isn't text"),
    ],
    ids=["regex", "placeholder", "window", "unseen", "time", "title", "logsource"],
)
def test_a_rule_a_hunt_couldnt_run_fails_by_name_and_the_run_goes_on(env, change, says):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    bad = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    rule = {
        "title": "Bad",
        "id": bad,
        "logsource": {"category": "process_creation", "product": "windows"},
        **_detection({"Image": "x"}),
    } | change
    GitCrud(env.gc.repo, sigma_registry()).put(
        RULES_CLASS,
        bad,
        {"id": bad, "title": rule["title"], "rule": rule},
        "tester",
        message="seed",
    )
    env.selection.select(bad, actor="tester")

    report = _propagator(env).propagate()

    assert report.created == [binding_rule_id(_ID, "windows-audit")]
    [failed] = report.failed
    assert (failed["sigma_rule_id"], says in failed["error"]) == (bad, True), failed
    assert not env.rules.exists(binding_rule_id(bad, "windows-audit"))


# -- Task A: drift is honoured -------------------------------


def test_propagate_skips_drifted_sigma_rule_not_clobbering(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()  # first generation

    # operator adopts the sigma rule (local_edited=True) -> a re-propagate must skip
    env.catalog.adopt_rule(_ID, actor="op")
    report = prop.propagate()
    rid = binding_rule_id(_ID, "windows-audit")
    assert report.updated == []
    assert [s["rule_id"] for s in report.skipped_drifted] == [rid]
    # the binding still runs in the hunt (not deleted)
    assert rid in [r["rule_name"] for r in env.hunts.get(sigma_hunt_name("windows-audit"))["rules"]]


def test_force_regenerates_a_drifted_rule(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()
    env.catalog.adopt_rule(_ID, actor="op")

    report = prop.propagate(force=True)
    assert report.updated == [binding_rule_id(_ID, "windows-audit")]
    assert report.skipped_drifted == []


def test_propagate_skips_hand_edited_binding(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()

    # operator hand-edits the generated binding's WHERE clause
    rid = binding_rule_id(_ID, "windows-audit")
    edited = env.rules.get(rid).model_copy(update={"where_clause": "hacked = 1"})
    env.rules.save(edited)

    report = prop.propagate()  # sigma rule is clean, but the binding drifted
    assert [s["rule_id"] for s in report.skipped_drifted] == [rid]
    assert env.rules.get(rid).where_clause == "hacked = 1"  # not clobbered


def test_first_generation_of_a_drifted_rule_still_generates(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    env.catalog.adopt_rule(_ID, actor="op")  # drifted BEFORE any binding exists

    report = _propagator(env).propagate()
    # nothing to clobber on first generation -> created, not skipped
    assert report.created == [binding_rule_id(_ID, "windows-audit")]
    assert report.skipped_drifted == []


def test_clean_repropagate_is_idempotent_content(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()
    rid = binding_rule_id(_ID, "windows-audit")
    created_at = env.rules.get(rid).created_at

    prop.propagate()  # clean re-run regenerates but preserves created_at
    assert env.rules.get(rid).created_at == created_at


# -- Task B: rule -> hunt binding ----------------------------


def test_propagate_creates_per_source_hunt_including_binding(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)

    _propagator(env).propagate(hunt_cron="*/5 * * * *", hunt_customers=["acme"])
    hunt = env.hunts.get(sigma_hunt_name("windows-audit"))
    rid = binding_rule_id(_ID, "windows-audit")
    assert [r["rule_name"] for r in hunt["rules"]] == [rid]
    assert hunt["cron"] == "*/5 * * * *"
    assert hunt["customers"] == ["acme"]
    assert hunt["global_source_table_name"] == "dfe.windows-audit"


def test_a_new_hunt_stores_the_tenant_ids_its_customers_resolve_to(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    orgs = [Org(name="acme", org_ids=["acme-1", "acme-2"]), Org(name="globex")]

    _propagator(env, orgs).propagate(hunt_customers=["acme", "globex"])

    hunt = env.hunts.get(sigma_hunt_name("windows-audit"))
    assert hunt["customer_tenant_ids"] == {"acme": ["acme-1", "acme-2"], "globex": ["globex"]}


def test_a_new_hunt_naming_no_customer_reads_no_org(env):
    """Not the rows tagged ``default``: a hunt with no customers runs nothing."""
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)

    _propagator(env).propagate()

    hunt = env.hunts.get(sigma_hunt_name("windows-audit"))
    assert hunt["customers"] == []
    assert hunt["customer_tenant_ids"] == {}


def test_propagate_preserves_existing_hunt_rules_and_overrides(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    # a pre-existing per-source hunt with an operator rule + a per-rule override
    env.hunts.save(
        sigma_hunt_name("windows-audit"),
        {
            "display_name": "Windows",
            "cron": "*/10 * * * *",
            "global_target_table_name": "detection",
            "customers": ["acme"],
            "rules": [{"rule_name": "operator_rule", "target_table_name": "custom"}],
        },
    )

    _propagator(env).propagate()
    hunt = env.hunts.get(sigma_hunt_name("windows-audit"))
    by_name = {r["rule_name"]: r for r in hunt["rules"]}
    # the operator rule + its override survive. The binding is appended
    assert by_name["operator_rule"]["target_table_name"] == "custom"
    assert binding_rule_id(_ID, "windows-audit") in by_name
    assert hunt["cron"] == "*/10 * * * *"  # existing hunt fields untouched


def test_propagate_without_hunts_flag_creates_no_hunt(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)

    report = _propagator(env).propagate(create_hunts=False)
    assert report.created == [binding_rule_id(_ID, "windows-audit")]
    assert report.hunts_touched == []
    assert env.hunts.list_hunts() == []


# -- Bindings CRUD -------------------------------------------


def test_list_bindings_reports_live_drift(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()

    bindings = prop.list_bindings()
    assert len(bindings) == 1
    assert bindings[0]["drift"] is False

    env.catalog.adopt_rule(_ID, actor="op")  # catalogue now local_edited
    assert prop.list_bindings()[0]["drift"] is True


def test_get_binding_none_for_non_sigma_rule(env):
    from dfe_engine.hunts.rule_model import Rule

    env.rules.save(Rule(rule_id="plain", name="Plain", where_clause="x = 1"))
    prop = _propagator(env)
    assert prop.get_binding("plain") is None
    assert prop.get_binding("does_not_exist") is None


def test_delete_binding_removes_rule_and_unlinks_hunt(env):
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    prop = _propagator(env)
    prop.propagate()
    rid = binding_rule_id(_ID, "windows-audit")

    routing = prop.delete_binding(rid)
    assert routing is not None
    assert routing.review_required is False  # directory backend: nothing to review
    assert env.rules.exists(rid) is False
    # the per-source hunt held only this binding -> removed when emptied
    assert sigma_hunt_name("windows-audit") not in [h["name"] for h in env.hunts.list_hunts()]


def test_delete_binding_none_for_non_sigma_rule(env):
    from dfe_engine.hunts.rule_model import Rule

    env.rules.save(Rule(rule_id="plain", name="Plain", where_clause="x = 1"))
    prop = _propagator(env)
    assert prop.delete_binding("plain") is None
    assert env.rules.exists("plain") is True  # a hand-authored rule is not touched


# -- Review routing (production+team) ------------------------


class _RecordingForge:
    """ForgeProvider double: one PR per review branch, numbered in order."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.calls.append({"head": head, "base": base, "title": title, "body": body})
        number = len(self.calls)
        return PullRequest(number=number, url=f"http://forge/pr/{number}", branch=head)


def _rebind(env, *, environment: str, mode: str, forge=None) -> None:
    """Point the rule + hunt registries at the deploy repo, at one write posture."""

    def _store(cls_name: str) -> DeployRepoStore:
        return DeployRepoStore(env.gc, cls_name, environment=environment, mode=mode, forge=forge)

    env.rules.close()
    env.hunts.close()
    env.rules = RuleRegistry(deploy_repo=_store("rules"))
    env.hunts = HuntConfigRegistry(deploy_repo=_store("hunts"))


@pytest.fixture
def review_env(env):
    """The same stores, with rules + hunts written at a production+team posture.

    Rebinding the two registries onto the deploy repo is what makes route_write
    refuse main, so a propagate here lands every write on a review branch.
    """
    env.forge = _RecordingForge()
    _rebind(env, environment="production", mode="team", forge=env.forge)
    return env


def test_propagate_says_review_required_and_names_every_branch(review_env):
    """The report cannot read created/updated while every write sits unmerged."""
    _add_windows_source(review_env)
    _import_and_select(review_env, _rule_yaml(), _ID)
    rid = binding_rule_id(_ID, "windows-audit")

    report = _propagator(review_env).propagate()

    assert report.created == [rid]
    assert report.review_required is True
    # one branch and one PR per write: the binding rule, then the per-source hunt
    assert len(report.review_branches) == 2
    assert report.pr_urls == ["http://forge/pr/1", "http://forge/pr/2"]
    assert all(b.startswith("dfe/") for b in report.review_branches)
    assert report.as_dict()["review_required"] is True
    # main never got either file, so the hunt runner's git-sync does not serve them
    assert not (review_env.gc.repo_path / "config" / "rules" / f"{rid}.yaml").exists()
    assert not (
        review_env.gc.repo_path / "config" / "hunts" / f"{sigma_hunt_name('windows-audit')}.yaml"
    ).exists()


def test_a_write_that_fails_part_way_reports_the_branches_already_opened(review_env, monkeypatch):
    """The binding rule's branch and PR exist when the hunt write fails, so the error names them."""
    _add_windows_source(review_env)
    _import_and_select(review_env, _rule_yaml(), _ID)

    def refuse(*_args, **_kwargs):
        raise RuntimeError("forge unavailable")

    monkeypatch.setattr(review_env.hunts, "save", refuse)

    with pytest.raises(PropagationError) as stopped:
        _propagator(review_env).propagate()

    report = stopped.value.report
    assert report.error == "forge unavailable"
    assert report.created == [binding_rule_id(_ID, "windows-audit")]
    assert report.review_required is True
    assert len(report.review_branches) == 1
    assert report.pr_urls == ["http://forge/pr/1"]
    assert report.as_dict()["error"] == "forge unavailable"


_OTHER = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"


@pytest.fixture(params=["directory", "deploy repo"])
def two_rules(env, request):
    """Two rules propagated once, in each store the registries keep their files in."""
    _add_windows_source(env)
    for rule_id in (_ID, _OTHER):
        _import_and_select(env, _rule_yaml(rule_id), rule_id)
    if request.param == "deploy repo":
        _rebind(env, environment="dev", mode="solo")
    assert len(_propagator(env).propagate().created) == 2
    return env


def _file(env, kind: str) -> Path:
    if kind == "rules":
        return env.rules.directory / f"{binding_rule_id(_ID, 'windows-audit')}.yaml"
    return env.hunts.directory / f"{sigma_hunt_name('windows-audit')}.yaml"


def _write(env, path: Path, text: str) -> None:
    """Change a stored file as another replica or a person would, past the registry."""
    if path.is_relative_to(env.gc.repo_path):
        env.gc.repo.publish({str(path.relative_to(env.gc.repo_path)): text}, "edit")
    else:
        path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("stored", ["a: [", "- a list", "severity: 3"])
def test_a_rule_whose_file_cant_be_read_fails_by_itself(two_rules, stored):
    broken, other = _file(two_rules, "rules"), binding_rule_id(_OTHER, "windows-audit")
    _write(two_rules, broken, stored)

    report = _propagator(two_rules).propagate()

    assert report.updated == [other]
    assert [(f["sigma_rule_id"], f["source"]) for f in report.failed] == [(_ID, "windows-audit")]
    assert report.hunts_touched == [sigma_hunt_name("windows-audit")]
    assert broken.read_text(encoding="utf-8") == stored


def test_a_hunt_whose_file_cant_be_read_is_left_and_named(two_rules):
    broken = _file(two_rules, "hunts")
    _write(two_rules, broken, "a: [")

    report = _propagator(two_rules).propagate()

    assert len(report.updated) == 2
    assert report.hunts_touched == []
    assert [w.split(" was left")[0] for w in report.warnings] == [f"hunt {broken.stem}"]
    assert broken.read_text(encoding="utf-8") == "a: ["


def test_a_deploy_repo_out_of_reach_stops_the_run(two_rules, monkeypatch):
    def unreachable(*_args, **_kwargs):
        raise GitopsUnavailableError("the deploy repo is out of reach")

    monkeypatch.setattr(two_rules.rules, "save", unreachable)

    with pytest.raises(PropagationError) as stopped:
        _propagator(two_rules).propagate()

    assert stopped.value.report.failed == []


@pytest.mark.parametrize("kind", ["rules", "hunts"])
def test_a_file_edited_while_the_run_works_is_left_alone(two_rules, monkeypatch, kind):
    path, registry = _file(two_rules, kind), getattr(two_rules, kind)
    edited = path.read_text(encoding="utf-8") + "# edited\n"
    save = registry.save

    def edit_first(*args, **kwargs):
        if path.read_text(encoding="utf-8") != edited:
            _write(two_rules, path, edited)
        return save(*args, **kwargs)

    monkeypatch.setattr(registry, "save", edit_first)

    report = _propagator(two_rules).propagate()

    assert path.read_text(encoding="utf-8") == edited
    told = [f["error"] for f in report.failed] + report.warnings
    assert len(told) == 1
    assert told[0].endswith("edited meanwhile, propagate again")


@pytest.mark.parametrize("ours", [True, False], ids=["the file", "another file"])
def test_a_commit_that_lands_under_a_write_costs_only_its_own_file(two_rules, monkeypatch, ours):
    """The check and the commit are two steps, so the commit is held to the revision checked."""
    _rebind(two_rules, environment="dev", mode="solo")
    _propagator(two_rules).propagate()
    path, put = _file(two_rules, "rules"), two_rules.gc.put
    target = path if ours else path.with_name("by_hand.yaml")
    edits = iter([path.read_text(encoding="utf-8") + "# edited\n"])

    def commit_first(*args, **kwargs):
        if (text := next(edits, None)) is not None:
            _write(two_rules, target, text)
        return put(*args, **kwargs)

    monkeypatch.setattr(two_rules.gc, "put", commit_first)

    report = _propagator(two_rules).propagate(force=True)

    assert len(report.failed) == ours
    assert len(report.updated) == 2 - ours
    assert target.read_text(encoding="utf-8").endswith("# edited\n")


def test_a_hunt_edited_on_disk_since_the_last_read_keeps_the_edit(two_rules):
    path = _file(two_rules, "hunts")
    _write(two_rules, path, path.read_text(encoding="utf-8").replace("*/15", "*/20"))
    _import_and_select(
        two_rules,
        _rule_yaml("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
    )

    _propagator(two_rules).propagate()

    hunt = two_rules.hunts.get(path.stem)
    assert hunt["cron"].startswith("*/20")
    assert len(hunt["rules"]) == 3


def test_delete_binding_says_review_required(env):
    """A delete the runner will keep running until the branch merges says so."""
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)
    _rebind(env, environment="dev", mode="solo")
    _propagator(env).propagate()
    rid = binding_rule_id(_ID, "windows-audit")

    forge = _RecordingForge()
    _rebind(env, environment="production", mode="team", forge=forge)
    routing = _propagator(env).delete_binding(rid)

    assert routing is not None
    assert routing.review_required is True
    assert routing.first_pr_url == routing.pr_urls[0]
    # the rule is still on main, so the hunt runner still compiles it
    assert (env.gc.repo_path / "config" / "rules" / f"{rid}.yaml").is_file()


def test_a_dev_posture_propagate_reports_no_review(env):
    """The directory-backed registries report nothing, so the report stays quiet."""
    _add_windows_source(env)
    _import_and_select(env, _rule_yaml(), _ID)

    report = _propagator(env).propagate()

    assert report.review_required is False
    assert report.review_branches == []
    assert report.pr_urls == []
