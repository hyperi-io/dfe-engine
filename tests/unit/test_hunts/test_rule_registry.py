"""Tests for RuleRegistry YAML identity fields."""

import pytest
from ruamel.yaml.error import YAMLError

from dfe_engine.gitcrud.engine import GitCrud, UnreadableResourceError
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.deploy_repo import DeployRepoStore, EditedMeanwhileError
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleNotFoundError, RuleRegistry, may_store
from dfe_engine.yaml_utils import yaml_dump_string, yaml_load_string


def test_rule_yaml_omits_file_name(tmp_path):
    reg = RuleRegistry(rules_directory=tmp_path, writable=True, refresh_interval=0)
    try:
        rule = Rule(
            rule_id="win_cert_01",
            name="Certutil Abuse",
            severity="high",
            where_clause="x = 1",
            original_sql="SELECT 1",
        )
        reg.save(rule)
        yaml_data = __import__("dfe_engine.yaml_utils", fromlist=["yaml_load"]).yaml_load(
            tmp_path / "win_cert_01.yaml"
        )
        assert "rule_id" not in yaml_data
        assert "name" not in yaml_data
        assert yaml_data["display_name"] == "Certutil Abuse"
        loaded = reg.get("win_cert_01")
        assert loaded.rule_id == "win_cert_01"
        assert loaded.name == "Certutil Abuse"
    finally:
        reg.close()


def test_deleting_a_name_outside_the_rules_dir_is_not_found_and_deletes_nothing(tmp_path):
    rules_dir = tmp_path / "rules"
    outside = tmp_path / "outside.yaml"
    outside.write_text("display_name: Outside\n", encoding="utf-8")
    reg = RuleRegistry(rules_directory=rules_dir, writable=True, refresh_interval=0)
    try:
        with pytest.raises(RuleNotFoundError):
            reg.delete("../outside")
    finally:
        reg.close()
    assert outside.is_file()


def test_saving_a_name_outside_the_rules_dir_is_refused_and_writes_nothing(tmp_path):
    rules_dir = tmp_path / "rules"
    reg = RuleRegistry(rules_directory=rules_dir, writable=True, refresh_interval=0)
    try:
        rule = Rule(rule_id="../escaped", name="Escaped", where_clause="x = 1")
        with pytest.raises(ValueError, match="rule name"):
            reg.save(rule)
    finally:
        reg.close()
    assert not (tmp_path / "escaped.yaml").exists()


@pytest.mark.parametrize(
    "where",
    [
        "a = 1",
        "(host = 'web 1') AND match(msg, 'a\\.b')",
        "msg = 'x: y # z'",
        "`_json`.a = 'b'",
        "'a' = b",
        "msg = 'caf\u00e9'",
        "msg = 'tab\there'",
        "msg = 'line\nbreak'",
        'msg = "quoted"',
        "%a",
        "msg = '" + "word " * 60 + "'",
    ],
)
def test_a_rule_file_may_store_the_condition_it_was_written_with(where):
    assert may_store(yaml_dump_string({"display_name": "x", "where_clause": where}), where)


@pytest.mark.parametrize(
    "text",
    [
        "where_clause: (host = 'web 1')\n  AND match(msg, 'a\\.b')\n",
        "where_clause: >-\n  (host = 'web 1') AND\n  match(msg, 'a\\.b')\n",
        "where_clause: |-\n  (host = 'web 1') AND match(msg, 'a\\.b')\n",
        "where_clause: \"(host = 'web\\x201') AND match(msg, 'a\\\\.b')\"\n",
        "where_clause:\n  (host = 'web 1') AND match(msg, 'a\\.b')\n",
        "x: &w (host = 'web 1') AND match(msg, 'a\\.b')\nwhere_clause: *w\n",
        "{where_clause: \"(host = 'web\\x201') AND match(msg, 'a\\\\.b')\"}\n",
        "where_clause: # why\n  \"(host = 'web\\x201') AND match(msg, 'a\\\\.b')\"\n",
        'description: "a\nwhere_clause: b"\n'
        "where_clause: \"(host = 'web\\x201') AND match(msg, 'a\\\\.b')\"\n",
    ],
    ids=[
        "folded",
        "folded block",
        "block",
        "double-quoted",
        "next line",
        "alias",
        "flow",
        "comment first",
        "named in a description",
    ],
)
def test_a_rule_file_written_by_hand_may_store_it_too(text):
    where = "(host = 'web 1') AND match(msg, 'a\\.b')"

    assert yaml_load_string(text)["where_clause"] == where
    assert may_store(text, where)


def test_a_rule_file_with_another_condition_may_not_store_it():
    assert not may_store("display_name: x\nwhere_clause: a = 2\n", "a = 3")


def test_a_delete_made_from_text_the_file_no_longer_holds_is_refused(tmp_path):
    registry = RuleRegistry(str(tmp_path))
    file = tmp_path / "mine.yaml"
    file.write_text("severity: low\nwhere_clause: 1 = 1\n", encoding="utf-8")
    stored, _rule = registry.read("mine")
    file.write_text("severity: high\nwhere_clause: 1 = 1\n", encoding="utf-8")

    with pytest.raises(EditedMeanwhileError):
        registry.delete("mine", expected=stored)
    assert file.exists()

    registry.delete("mine", expected=registry.read("mine")[0])
    assert not file.exists()


@pytest.mark.parametrize(
    "text",
    ["[not: valid", "- a list", "where_clause: a = 1\nseverity: [1]", "", "# cut\n", "{}"],
)
def test_a_rule_file_holding_no_rule_is_unreadable_and_still_holds_its_name(tmp_path, text):
    crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False))
    registry = RuleRegistry(
        deploy_repo=DeployRepoStore(crud, "rules", environment="dev", mode="team")
    )
    registry.directory.mkdir(parents=True, exist_ok=True)
    (registry.directory / "damaged.yaml").write_text(text, encoding="utf-8")

    with pytest.raises(UnreadableResourceError):
        registry.get("damaged")
    with pytest.raises((ValueError, YAMLError)):
        registry.read("damaged")
    (registry.directory / "closed.yaml").mkdir()
    with pytest.raises(UnreadableResourceError):
        registry.read("closed")
    (registry.directory / "closed.yaml").rmdir()

    assert registry.list_rules() == []
    assert registry.name_exists("damaged")


def test_a_rule_whose_file_went_since_the_store_read_it_is_absent(tmp_path):
    registry = RuleRegistry(str(tmp_path))
    (tmp_path / "mine.yaml").write_text("where_clause: 1 = 1\n", encoding="utf-8")
    registry._require_store().refresh()
    (tmp_path / "mine.yaml").unlink()

    assert registry.read("mine") == ("", None)
