#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_generated_hunts.py
#  Purpose:      A generated hunt loads each rule for its own orgs, and one bad rule stops no other
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Hunts whose rules hold a bound condition, loaded from files as the runner loads them."""

from pathlib import Path
from typing import Any

import pytest

from dfe_engine.hunts import spec_loader
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.validator import HuntValidator
from dfe_engine.sigma.bound_condition import _digest, to_yaml
from dfe_engine.sigma.nodes import ANY, Constant, Text
from dfe_engine.sigma.plain_sql import Column
from dfe_engine.yaml_utils import yaml_dump

WHERE = "`kind` = 'x'"
FIELDS: dict[str | None, Column] = {"kind": Column("`kind`")}
BLOCK = to_yaml(Constant(True), Text("kind", ("x", ANY)), FIELDS, WHERE)


def _block(**changed: Any) -> dict[str, Any]:
    """The block as a writer of *changed* leaves it, its digest and all."""
    return BLOCK | changed | {"digest": _digest(BLOCK | changed, WHERE)}


ORIGIN = {"author": "A. Writer", "tags": ["attack.t1"]}
TENANTS = {"acme": ["a1", "a2"], "beta": ["b1"]}


@pytest.fixture
def files(tmp_path):
    """Writes rules and a hunt of them, and loads it."""

    class Files:
        root = tmp_path

        def rule(self, name: str, **fields: Any) -> None:
            registry = RuleRegistry(
                rules_directory=self.root / "rules", writable=True, refresh_interval=0
            )
            given = {"where_clause": WHERE, "bound_condition": BLOCK, "origin": ORIGIN} | fields
            registry.save(Rule.model_validate(given | {"rule_id": name, "name": name}))
            registry.close()

        def hunt(self, rules: list[Any], **fields: Any) -> None:
            (self.root / "hunts").mkdir(exist_ok=True)
            hunt = {
                "cron": "*/5 * * * *",
                "global_source_table_name": "dfe.main",
                "customers": list(TENANTS),
                "customer_tenant_ids": TENANTS,
                "rules": [{"rule_name": r} if isinstance(r, str) else r for r in rules],
            }
            yaml_dump(hunt | fields, self.root / "hunts" / "h.yaml")

        def load(self) -> HuntSpec:
            return load_specs(
                self.root / "hunts", rules_dir=self.root / "rules", default_target="dfe.detection"
            )["h"]

    return Files()


def _batched(spec: HuntSpec) -> dict[str, tuple[str, ...]]:
    return {name: rule.tenant_ids for group in spec.batches for name, rule in group.rules.items()}


def test_a_rule_with_a_bound_condition_runs_in_a_batch(files):
    files.rule("plain", bound_condition=None, origin=None)
    files.rule("bound", severity="high")
    files.hunt(["plain", "bound"])

    spec = files.load()

    assert [statement.rule_id for statement in spec.queries] == ["plain"]
    [group] = spec.batches
    rule = group.rules["bound"]
    assert (rule.source, rule.target) == (("dfe", "main"), ("dfe", "detection"))
    assert (rule.severity, rule.author, rule.tags) == ("high", "A. Writer", ("attack.t1",))
    assert rule.condition == Text("kind", ("x", ANY))
    assert rule.tenant_ids == ("a1", "a2", "b1")


@pytest.mark.parametrize(
    ("edit", "runs"),
    [
        ({"where_clause": "`kind` = 'y'"}, "`kind` = 'y'"),
        ({"bound_condition": BLOCK | {"condition": True}}, WHERE),
        ({"bound_condition": BLOCK | {"form": 2}}, WHERE),
        ({"where_clause": "`kind` = 'y'", "bound_condition": {"form": 0}}, "`kind` = 'y'"),
        ({"bound_condition": _block(form=2)}, WHERE),
        ({"bound_condition": _block(condition={"like": 1})}, WHERE),
        ({"bound_condition": _block(fields=[{"name": "kind", "text": " "}])}, WHERE),
    ],
)
def test_a_rule_whose_block_isnt_as_written_runs_the_where_it_shows(files, edit, runs):
    files.rule("r", **edit)
    files.hunt(["r"])

    spec = files.load()

    assert (spec.batches, spec.missed_rules) == ([], {})
    assert runs in spec.queries[0].sql
    assert spec.queries[0].summary_params["dfe_rule_author"] == "A. Writer"


@pytest.mark.parametrize(
    ("bad", "says"),
    [
        ({"bound_condition": _block(fields=[{"name": "kind", "text": "url('x')"}])}, "refused: "),
        ({"bound_condition": _block(fields=[{"name": "kind", "text": "`_org_id`"}])}, "refused: "),
        ({"origin": {"author": "\ud83d"}}, "no UTF-8 form"),
        ({"origin": {"tags": ["x" * 257]}}, "its tag is 257 bytes"),
        ({"origin": {"author": "{unseen}"}}, "holds {unseen}"),
        ({"bound_condition": None, "where_clause": "f(("}, "refused: "),
        (
            {"origin": {"feed": "sigmahq", "item": "one", "source": "other"}},
            "runs in the hunt generated for its source",
        ),
        (None, "unreadable"),
    ],
)
def test_a_rule_that_cant_be_compiled_is_a_miss_and_the_others_run(files, bad, says):
    if bad is not None:
        files.rule("bad", **bad)
    files.rule("good")
    files.hunt(["bad", "good"])

    spec = files.load()

    assert list(_batched(spec)) == ["good"]
    assert list(spec.missed_rules) == ["bad"]
    assert says in spec.missed_rules["bad"]
    assert str(files.root) not in spec.missed_rules["bad"]


def test_each_rule_is_for_the_orgs_of_its_list_less_those_held(files):
    for name in ("both", "less", "one", "none", "hand"):
        files.rule(name)
    files.rule("hand", bound_condition=None)
    files.hunt(
        [
            {"rule_name": "both", "orgs": "a", "over": {"acme": 4210}},
            {"rule_name": "less", "orgs": "a", "held": {"beta": {"matches": 4210}}},
            {"rule_name": "one", "orgs": "b"},
            {"rule_name": "none", "orgs": "b", "held": {"acme": {"stopped": True}}},
            {"rule_name": "hand", "orgs": "a", "held": {"acme": {"unmeasured": "slow"}}},
        ],
        org_lists={"a": ["acme", "beta"], "b": ["acme"]},
    )

    spec = files.load()

    everyone = ("a1", "a2", "b1")
    assert _batched(spec) == {
        "both": everyone,
        "less": everyone,
        "one": ("a1", "a2"),
    }
    assert {name: set(r.held) for g in spec.batches for name, r in g.rules.items() if r.held} == {
        "less": {"b1"}
    }
    [hand] = spec.queries
    assert "._org_id IN ('b1')" in hand.sql
    assert "a1" not in hand.sql + hand.count_sql
    assert spec.missed_rules == {}


@pytest.mark.parametrize(
    ("entry", "tenants", "says", "reads"),
    [
        ({}, TENANTS, "names no org list", None),
        ({"orgs": None}, TENANTS, "names no org list", None),
        ({"orgs": "a", "held": []}, TENANTS, "'held' that isn't a mapping", None),
        ({"orgs": "a", "held": None}, TENANTS, "", ("a1", "a2", "b1")),
        ({"orgs": "z"}, TENANTS, "names the org list 'z', which the hunt doesn't have", None),
        ({"orgs": ["acme"]}, TENANTS, "names the org list ['acme']", None),
        ({"orgs": "a", "held": ["acme"]}, TENANTS, "'held' that isn't a mapping", None),
        ({"orgs": "a"}, {"beta": ["b1"]}, "holds no tenant ids for acme", ("b1",)),
        ({"orgs": "a"}, {"acme": [], "beta": ["b1"]}, "holds no tenant ids for acme", ("b1",)),
        ({"orgs": "a", "held": {"acme": {}}}, {"beta": ["b1"]}, "", ("b1",)),
        ({"orgs": "a"}, {}, "holds no tenant ids for acme, beta", None),
        ({"orgs": "outside"}, TENANTS, "holds no tenant ids for other", None),
    ],
)
def test_an_org_the_hunt_cant_place_is_a_miss_and_never_every_org(
    files, entry, tenants, says, reads
):
    files.rule("r")
    files.hunt(
        [{"rule_name": "r"} | entry],
        org_lists={"a": ["acme", "beta"], "outside": ["other"]},
        customer_tenant_ids=tenants,
    )

    spec = files.load()

    assert _batched(spec) == ({} if reads is None else {"r": reads})
    assert says in spec.missed_rules.get("r", "")
    assert bool(spec.missed_rules) == bool(says)
    assert spec.idle == ("no tenant ids" in says and reads is None)
    assert spec.unresolved_customers == []


@pytest.mark.parametrize(
    ("rules", "hunt"),
    [
        ([], {}),
        ([], {"customers": [], "customer_tenant_ids": {}}),
        ([{"rule_name": "r", "orgs": "a", "held": {"acme": {"matches": 9}}}], {}),
        ([{"rule_name": "r", "orgs": "empty"}], {}),
    ],
)
def test_a_generated_hunt_with_nothing_to_run_is_idle(files, rules, hunt):
    files.rule("r")
    files.hunt(rules, org_lists={"a": ["acme"], "empty": []}, **hunt)

    spec = files.load()

    assert spec.idle
    assert (spec.queries, spec.batches, spec.missed_rules) == ([], [], {})


def test_a_hand_written_hunt_with_no_rules_is_not_idle(files):
    files.hunt([])

    assert not files.load().idle


def test_a_load_reads_hunts_and_rules_of_one_revision(files, monkeypatch):
    """git-sync moves its link and deletes the old checkout while the hunts are read."""
    link = files.root / "current"
    for revision in ("one", "two"):
        files.root = link.parent / revision
        files.root.mkdir()
        files.rule("r", severity="low" if revision == "one" else "high")
        files.hunt([{"rule_name": "r", "orgs": revision}], org_lists={revision: ["acme"]})
    link.symlink_to("one")
    files.root = link
    whole = spec_loader.compile_hunt_queries
    seen: list[Path] = []

    def moved_on(definition, *args, rules_dir, **kwargs):
        seen.append(rules_dir)
        if len(seen) == 1:
            link.unlink()
            link.symlink_to("two")
            (link.parent / "one" / "rules" / "r.yaml").unlink()
        return whole(definition, *args, rules_dir=rules_dir, **kwargs)

    monkeypatch.setattr(spec_loader, "compile_hunt_queries", moved_on)

    spec = files.load()

    assert [path.parent.name for path in seen] == ["one", "two"]
    assert spec.missed_rules == {}
    assert [r.severity for group in spec.batches for r in group.rules.values()] == ["high"]


def test_a_checkout_that_never_stops_moving_is_not_loaded(files, monkeypatch):
    files.hunt([])
    seen = iter(range(100))
    monkeypatch.setattr(
        spec_loader, "_one_revision", lambda *dirs: (files.root / "hunts", next(seen))
    )
    monkeypatch.setattr(spec_loader, "_load_revision", lambda *args, **kwargs: {})

    with pytest.raises(spec_loader.CheckoutMovingError):
        files.load()


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({"org_lists": {}, "rules": []}, None),
        ({"org_lists": {"a": ["acme"]}, "rules": [{"rule_name": "r", "orgs": "a"}]}, None),
        ({"org_lists": {}, "rules": [{"rule_name": "r", "orgs": "a"}]}, "org list 'a'"),
        ({"org_lists": {"a": []}, "rules": [{"rule_name": "r"}]}, "names no org list"),
        ({"org_lists": {"a": []}, "rules": [{"rule_name": "r"}], "enabled": False}, None),
        ({"org_lists": {"a": "acme"}, "rules": []}, "'org_lists'"),
        ({"org_lists": None, "rules": []}, "'org_lists'"),
        ({"rules": []}, "Customers"),
    ],
)
def test_only_a_hunt_with_org_lists_is_saved_with_no_customers(tmp_path, fields, refusal):
    hunt = {"cron": "*/5 * * * *", "log_buffer": 60, "global_source_table_name": "main"} | fields
    refused = None
    try:
        HuntValidator.validate_hunt_configuration(hunt, tmp_path, "_timestamp_load")
    except ValueError as exc:
        refused = str(exc)

    assert refused is None if refusal is None else refusal in str(refused)
