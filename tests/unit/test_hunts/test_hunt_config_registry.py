"""Tests for hunt config registry helpers."""

import pytest
from ruamel.yaml.error import YAMLError

from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.alert import AlertDestination, AlertDestinationRegistry
from dfe_engine.hunts.alert_hunt_link import (
    add_destination_to_hunt,
    delete_destinations_owned_by_hunt,
)
from dfe_engine.hunts.deploy_repo import DeployRepoStore
from dfe_engine.hunts.hunt_config_registry import (
    HuntConfigRegistry,
    default_display_name,
    resolve_display_name,
    strip_identity_fields_from_yaml,
)


class TestHuntNaming:
    def test_default_display_name(self):
        assert default_display_name("api_test_hunt") == "Api test hunt"
        assert default_display_name("my-hunt") == "My hunt"
        assert default_display_name("Test") == "Test"

    def test_resolve_display_name_prefers_display_name(self):
        assert resolve_display_name({"display_name": "Custom"}, "file") == "Custom"

    def test_resolve_display_name_legacy_name_field(self):
        assert resolve_display_name({"name": "Legacy"}, "file") == "Legacy"

    def test_strip_identity_fields(self):
        out = strip_identity_fields_from_yaml(
            {"name": "id", "hunt_id": "x", "display_name": "D", "cron": "*"}
        )
        assert "name" not in out
        assert "hunt_id" not in out
        assert out["display_name"] == "D"


@pytest.mark.parametrize(
    ("rules", "named"),
    [
        ("[certutil, {rule_name: other}]", ["certutil", "other"]),
        ("['  certutil ']", ["certutil"]),
        ("[{rule_name: 4625}]", ["4625"]),
        ("[{table: x}, 7, '']", []),
        ("certutil", []),
        ("", []),
    ],
    ids=["bare name", "padded name", "number", "no name", "not a list", "empty"],
)
def test_a_hunt_references_every_rule_the_runner_would_run(tmp_path, rules, named):
    (tmp_path / "nightly.yaml").write_text(f"rules: {rules}\n", encoding="utf-8")
    registry = HuntConfigRegistry(hunts_directory=tmp_path, writable=True, refresh_interval=0)
    try:
        [hunt] = registry.list_hunts()
        assert hunt["rules"] == named
    finally:
        registry.close()


@pytest.fixture(params=["directory", "deploy"])
def hunts(request, tmp_path):
    """A registry over each backend, and a call that stores a hunt file as it is given."""
    if request.param == "deploy":
        repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
        crud = GitCrud(repo, default_registry())
        store = DeployRepoStore(crud, "hunts", environment="dev", mode="solo")
        registry = HuntConfigRegistry(deploy_repo=store)
    else:
        registry = HuntConfigRegistry(hunts_directory=tmp_path, writable=True, refresh_interval=0)

    def write(name: str, text: str, encoding: str = "utf-8") -> None:
        if request.param == "deploy":
            repo.publish({f"config/hunts/{name}.yaml": text}, "by hand")
            (registry.directory / f"{name}.yaml").write_text(text, encoding=encoding)
        else:
            (tmp_path / f"{name}.yaml").write_text(text, encoding=encoding)
            registry._require_store().refresh()

    yield registry, write
    registry.close()


@pytest.mark.parametrize("text", ["# cut\n", "customers: [acme\n", "- a\n"])
def test_a_hunt_file_holding_no_hunt_is_unreadable(hunts, text):
    registry, write = hunts
    write("torn", text)

    [row] = registry.list_hunts()
    assert (row["name"], bool(row["error"])) == ("torn", True)
    assert registry.configs_that_may_use("soc") == ([], ["torn"])
    with pytest.raises(UnreadableResourceError):
        registry.hunt_names_referencing_destination("soc")
    with pytest.raises((UnreadableResourceError, YAMLError)):
        add_destination_to_hunt(registry, "torn", "soc", created_by="ana")


def test_a_deleted_hunts_destination_stays_while_a_hunt_is_unread(hunts):
    registry, write = hunts
    write("torn", "alerts: {destinations: [soc]\n")
    destinations = AlertDestinationRegistry()
    destinations.add(AlertDestination(name="soc", url="json://h.invalid/x", hunt_name="nightly"))

    left = delete_destinations_owned_by_hunt(
        destinations, registry, "nightly", named=["soc"], held=False
    )

    assert left == ["soc"]
    assert destinations.get("soc").name == "soc"


@pytest.mark.parametrize(
    ("close", "encoding"), [("", "utf-8"), ("}  # café", "latin-1")], ids=["yaml", "utf-8"]
)
def test_a_hunt_file_that_does_not_load_holds_the_tenant_ids_in_it(hunts, close, encoding):
    registry, write = hunts
    write("torn", f"customers: [acme]\ncustomer_tenant_ids: {{acme: [t1, 't2']{close}\n", encoding)

    def held(org: str, *ids: str) -> list[list[str]]:
        return [each.tenant_ids for each in registry.tenant_id_holders(org, ids)]

    assert held("newcorp", "t1", "t2", "t") == [["t1", "t2"]]
    assert held("newcorp", "t", "t3") == []
    assert held("acme", "t1") == []


def test_a_destination_in_place_of_the_list_is_kept_and_unlinked_as_one_in_it(hunts):
    registry, write = hunts
    write("nightly", "cron: 5 * * * *\nalerts: {destinations: oncall}\n")

    add_destination_to_hunt(registry, "nightly", "soc", created_by="ana")
    assert registry.alert_destination_names_for_hunt("nightly") == ["oncall", "soc"]

    write("nightly", "cron: 5 * * * *\nalerts: {destinations: oncall}\n")
    assert registry.unlink_destination("oncall", created_by="ana")[0] == ["nightly"]
    assert registry.get("nightly")["alerts"] == {"destinations": []}
