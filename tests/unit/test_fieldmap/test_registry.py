"""Tests for FieldMapRegistry -- CRUD, listing, and the shipped base."""

import threading
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import pytest

from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import (
    FieldMapFileError,
    FieldMapNotFoundError,
    FieldMapReadOnlyError,
    FieldMapRegistry,
    FieldMapValidationError,
    require_known_default_standard,
)
from dfe_engine.yaml_utils import yaml_dump
from tests.support.present import present

# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------


def _make_field_map(
    standard: str = "sigma",
    source: str | None = None,
    mappings: dict[str, str] | None = None,
    **kwargs,
) -> FieldMap:
    return FieldMap(
        standard=standard,
        source=source,
        mappings=mappings or {},
        **kwargs,
    )


# ---------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------


@pytest.fixture
def field_maps_dir(tmp_path):
    d = tmp_path / "field-maps"
    d.mkdir()
    return d


@pytest.fixture
def registry(field_maps_dir):
    reg = FieldMapRegistry(
        field_maps_directory=field_maps_dir,
        writable=True,
        refresh_interval=0,
        shipped_directory=field_maps_dir.parent / "no-shipped-maps",
    )
    yield reg
    reg.close()


# ---------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------


class TestCRUD:
    def test_save_and_get_default(self, registry):
        fm = _make_field_map(mappings={"User": "user_name"})
        registry.save_map(fm)

        loaded = registry.get_map("sigma")
        assert loaded.standard == "sigma"
        assert loaded.source is None
        assert loaded.mappings == {"User": "user_name"}

    def test_save_and_get_source_specific(self, registry):
        fm = _make_field_map(
            source="windows-audit",
            mappings={"User": "account_name"},
        )
        registry.save_map(fm)

        loaded = registry.get_map("sigma", "windows-audit")
        assert loaded.source == "windows-audit"
        assert loaded.mappings == {"User": "account_name"}

    def test_save_from_dict(self, registry):
        data = {
            "standard": "ecs",
            "source": "linux-syslog",
            "mappings": {"source.ip": "source_ip"},
        }
        result = registry.save_map(data)
        assert isinstance(result, FieldMap)
        assert result.standard == "ecs"

        loaded = registry.get_map("ecs", "linux-syslog")
        assert loaded.mappings == {"source.ip": "source_ip"}

    def test_a_map_reads_back_as_it_was_saved(self, registry):
        words = ["on", "No", "1:30", "0o17", "~", "", "2026-01-01", "plain"]
        saved = registry.save_map(
            {
                "standard": "sigma",
                "version": "1:30",
                "description": "off",
                "mappings": {word or "empty": word for word in words},
                "sigma": {"*": [{"values": {"State": {"yes": "on", "no": "off"}}}]},
            }
        )
        assert registry.get_map("sigma") == saved

    def test_save_invalid_dict_raises(self, registry):
        with pytest.raises(FieldMapValidationError):
            registry.save_map({"standard": "123bad"})

    def test_get_not_found_raises(self, registry):
        with pytest.raises(FieldMapNotFoundError):
            registry.get_map("sigma", "nonexistent")

    def test_get_default_not_found_raises(self, registry):
        with pytest.raises(FieldMapNotFoundError):
            registry.get_map("sigma")

    def test_update_existing(self, registry):
        fm = _make_field_map(mappings={"User": "user_name"})
        registry.save_map(fm)

        updated = _make_field_map(mappings={"User": "account_name", "Image": "proc"})
        registry.save_map(updated)

        loaded = registry.get_map("sigma")
        assert loaded.mappings == {"User": "account_name", "Image": "proc"}

    def test_delete_existing(self, registry):
        fm = _make_field_map(
            source="windows-audit",
            mappings={"User": "user_name"},
        )
        registry.save_map(fm)
        assert registry.operator_map_exists("sigma", "windows-audit")

        registry.delete_map("sigma", "windows-audit")
        assert not registry.operator_map_exists("sigma", "windows-audit")

    def test_delete_nonexistent_is_noop(self, registry):
        registry.delete_map("sigma", "nonexistent")

    def test_a_standard_whose_map_is_named_yml_is_known(self, tmp_path):
        (tmp_path / "brewery").mkdir()
        (tmp_path / "brewery" / "_default.yml").write_text("", encoding="utf-8")

        require_known_default_standard("brewery", tmp_path)

    def test_delete_takes_a_map_the_operator_named_yml(self, registry):
        registry.save_map(_make_field_map(source="windows-audit"))
        saved = next(registry._directory.glob("sigma/windows-audit.yaml"))
        saved.rename(saved.with_suffix(".yml"))
        registry.check_for_change()

        registry.delete_map("sigma", "windows-audit")

        assert not registry.operator_map_exists("sigma", "windows-audit")

    def test_delete_passes_over_a_folder_named_like_a_map(self, registry):
        registry.save_map(_make_field_map(source="windows-audit"))
        (registry._directory / "sigma" / "windows-audit.yml").mkdir()

        registry.delete_map("sigma", "windows-audit")

        assert not (registry._directory / "sigma" / "windows-audit.yaml").exists()

    def test_delete_default(self, registry):
        fm = _make_field_map(mappings={"User": "user_name"})
        registry.save_map(fm)

        registry.delete_map("sigma")
        assert not registry.operator_map_exists("sigma")


# ---------------------------------------------------------------
# List
# ---------------------------------------------------------------


class TestList:
    def test_list_empty(self, registry):
        assert registry.list_maps() == []

    def test_list_multiple(self, registry):
        registry.save_map(_make_field_map(standard="sigma", mappings={"A": "a"}))
        registry.save_map(_make_field_map(standard="sigma", source="win", mappings={"B": "b"}))
        registry.save_map(_make_field_map(standard="ecs", mappings={"C": "c"}))

        results = registry.list_maps()
        assert len(results) == 3

        standards = {r["standard"] for r in results}
        assert standards == {"sigma", "ecs"}

    def test_list_filtered_by_standard(self, registry):
        registry.save_map(_make_field_map(standard="sigma", mappings={"A": "a"}))
        registry.save_map(_make_field_map(standard="ecs", mappings={"B": "b"}))

        sigma_results = registry.list_maps(standard="sigma")
        assert len(sigma_results) == 1
        assert sigma_results[0]["standard"] == "sigma"

    def test_list_includes_metadata(self, registry):
        registry.save_map(
            _make_field_map(
                standard="ecs",
                source="windows-audit",
                mappings={"source.ip": "source_ip", "user.name": "user_name"},
                version="8.11",
            )
        )

        results = registry.list_maps()
        assert len(results) == 1
        entry = results[0]
        assert entry["standard"] == "ecs"
        assert entry["source"] == "windows-audit"
        assert entry["is_default"] is False
        assert entry["version"] == "8.11"
        assert entry["mapping_count"] == 2
        assert entry["updated_at"] is not None


# ---------------------------------------------------------------
# Map Exists
# ---------------------------------------------------------------


class TestOperatorMapExists:
    def test_exists(self, registry):
        registry.save_map(_make_field_map(mappings={"A": "a"}))
        assert registry.operator_map_exists("sigma") is True

    def test_not_exists(self, registry):
        assert registry.operator_map_exists("sigma") is False

    def test_exists_source_specific(self, registry):
        registry.save_map(_make_field_map(source="windows-audit", mappings={"A": "a"}))
        assert registry.operator_map_exists("sigma", "windows-audit") is True
        assert registry.operator_map_exists("sigma", "linux-syslog") is False


# ---------------------------------------------------------------
# The shipped maps under the operator's
# ---------------------------------------------------------------


@pytest.fixture
def shipped(field_maps_dir):
    """A registry over the maps the installed dfe-schemas ships."""
    reg = FieldMapRegistry(field_maps_directory=field_maps_dir, writable=True, refresh_interval=0)
    yield reg
    reg.close()


class TestShippedMaps:
    @pytest.mark.parametrize(
        ("standard", "field", "column"),
        [
            ("sigma", "EventID", "event_code"),
            ("sigma", "ParentImage", "process_parent_executable"),
            ("ecs", "source.ip", "source_ip"),
            ("cim", "user", "user_name"),
            ("ocsf", "actor.user.name", "user_name"),
        ],
    )
    def test_a_shipped_map_applies_with_nothing_copied(
        self, shipped, field_maps_dir, standard, field, column
    ):
        assert shipped.get_map(standard).mappings[field] == column
        assert list(field_maps_dir.iterdir()) == []

    def test_logsource_dependent_sigma_fields_have_no_default(self, shipped):
        mappings = shipped.get_map("sigma").mappings
        assert "CommandLine" not in mappings
        assert "User" not in mappings

    def test_every_shipped_standard_is_listed(self, shipped):
        listed = {entry["standard"] for entry in shipped.list_maps()}
        assert {"sigma", "ecs", "cim", "ocsf"} <= listed

    def test_the_operators_file_replaces_the_shipped_one(self, shipped):
        shipped.save_map(_make_field_map(mappings={"Custom": "custom_col"}))

        assert shipped.get_map("sigma").mappings == {"Custom": "custom_col"}
        assert shipped.operator_map_exists("sigma") is True

    def test_an_operators_map_keeps_the_shipped_renames_until_it_has_its_own(self, shipped):
        steps = shipped.get_map("ecs").sigma
        shipped.save_map(_make_field_map(standard="ecs", mappings={"Custom": "custom_col"}))
        assert shipped.rule_steps("ecs") == steps != {}

        own = {"windows": [{"fields": {"Image": "exe"}}]}
        shipped.save_map({"standard": "ecs", "sigma": own})
        assert list(shipped.rule_steps("ecs")) == ["windows"]

    def test_a_shipped_file_that_cant_be_read_is_named(self, tmp_path):
        (tmp_path / "shipped" / "acme").mkdir(parents=True)
        (tmp_path / "shipped" / "acme" / "_default.yaml").write_text(
            "standard: acme\nsigma: {windows: 1}\n", encoding="utf-8"
        )
        registry = FieldMapRegistry(
            tmp_path / "own",
            refresh_interval=0,
            writable=True,
            shipped_directory=tmp_path / "shipped",
        )
        registry.save_map(_make_field_map(standard="acme", mappings={"who": "user_name"}))

        with pytest.raises(FieldMapFileError, match=r"acme/_default\.yaml, key sigma\.windows"):
            registry.rule_steps("acme")

    @pytest.mark.parametrize("content", ["mappings: [", "- a list\n"], ids=["yaml", "list"])
    def test_an_operators_file_that_cant_be_read_is_not_replaced_by_the_shipped_one(
        self, shipped, field_maps_dir, content
    ):
        (field_maps_dir / "sigma").mkdir()
        (field_maps_dir / "sigma" / "_default.yaml").write_text(content, encoding="utf-8")

        with pytest.raises(FieldMapFileError, match=r"sigma/_default\.yaml can't be read"):
            shipped.get_map("sigma")

    def test_a_shipped_file_that_isnt_yaml_leaves_the_rest_listed(self, tmp_path):
        for standard, content in (("acme", "mappings: ["), ("globex", "standard: globex\n")):
            (tmp_path / "shipped" / standard).mkdir(parents=True)
            (tmp_path / "shipped" / standard / "_default.yaml").write_text(
                content, encoding="utf-8"
            )
        registry = FieldMapRegistry("", shipped_directory=tmp_path / "shipped")

        assert [entry["standard"] for entry in registry.list_maps()] == ["globex"]

    def test_deleting_the_operators_file_brings_the_shipped_one_back(self, shipped):
        shipped.save_map(_make_field_map(mappings={"Custom": "custom_col"}))
        shipped.delete_map("sigma")

        assert shipped.operator_map_exists("sigma") is False
        assert shipped.get_map("sigma").mappings["EventID"] == "event_code"

    def test_a_standard_is_whatever_has_a_map(self, tmp_path):
        (tmp_path / "shipped" / "acme").mkdir(parents=True)
        (tmp_path / "shipped" / "acme" / "_default.yaml").write_text(
            "standard: acme\nmappings:\n  who: user_name\n", encoding="utf-8"
        )
        reg = FieldMapRegistry(
            tmp_path / "operator",
            refresh_interval=0,
            shipped_directory=tmp_path / "shipped",
        )
        try:
            assert [entry["standard"] for entry in reg.list_maps()] == ["acme"]
            assert reg.get_map("acme").mappings == {"who": "user_name"}
        finally:
            reg.close()


# ---------------------------------------------------------------
# Multiple Standards Coexistence
# ---------------------------------------------------------------


class TestMultiStandard:
    def test_same_source_different_standards(self, registry):
        """Same source name under different standards should not conflict."""
        registry.save_map(
            _make_field_map(
                standard="sigma",
                source="windows-audit",
                mappings={"User": "user_name"},
            )
        )
        registry.save_map(
            _make_field_map(
                standard="ecs",
                source="windows-audit",
                mappings={"user.name": "user_name"},
            )
        )

        sigma = registry.get_map("sigma", "windows-audit")
        ecs = registry.get_map("ecs", "windows-audit")
        assert sigma.mappings == {"User": "user_name"}
        assert ecs.mappings == {"user.name": "user_name"}

    def test_default_and_source_coexist(self, registry):
        registry.save_map(
            _make_field_map(
                standard="sigma",
                mappings={"User": "user_name"},
            )
        )
        registry.save_map(
            _make_field_map(
                standard="sigma",
                source="windows-audit",
                mappings={"User": "account_name"},
            )
        )

        default = registry.get_map("sigma")
        specific = registry.get_map("sigma", "windows-audit")
        assert default.mappings["User"] == "user_name"
        assert specific.mappings["User"] == "account_name"


@pytest.mark.parametrize(
    ("operator", "file"),
    [
        pytest.param("own", "own/acme/_default.yaml", id="operators"),
        pytest.param("own", "own/acme/windows.yml", id="operators_yml"),
        pytest.param("own", "shipped/acme/_default.yaml", id="shipped"),
        pytest.param("", "shipped/acme/_default.yaml", id="shipped_with_no_operator"),
    ],
)
def test_a_map_changed_on_disk_tells_the_listeners_once(tmp_path, operator, file):
    registry = FieldMapRegistry(
        tmp_path / operator if operator else "",
        refresh_interval=0,
        shipped_directory=tmp_path / "shipped",
    )
    seen: list[str] = []
    registry.on_change(lambda: seen.append("changed"))
    assert registry.check_for_change() is False

    # A standard no listener could have named in advance, added as a file.
    yaml_dump({"standard": "acme", "mappings": {"who": "user_name"}}, tmp_path / file)

    assert registry.check_for_change() is True
    assert registry.check_for_change() is False
    assert seen == ["changed"]
    source = None if Path(file).stem == "_default" else Path(file).stem
    assert registry.get_map("acme", source).mappings == {"who": "user_name"}
    registry.close()


def test_a_shipped_map_is_watched_with_no_operator_directory(tmp_path):
    shipped = tmp_path / "shipped" / "acme" / "_default.yaml"
    yaml_dump({"standard": "acme", "mappings": {}}, shipped)
    registry = FieldMapRegistry("", refresh_interval=1, shipped_directory=tmp_path / "shipped")
    heard = threading.Event()
    registry.on_change(heard.set)

    yaml_dump({"standard": "acme", "mappings": {"who": "user_name"}}, shipped)

    assert heard.wait(60)
    registry.close()


def test_a_look_returns_only_after_another_has_told_the_listeners(tmp_path):
    registry = FieldMapRegistry(tmp_path, refresh_interval=0, shipped_directory=tmp_path / "none")
    inside, let_go = threading.Event(), threading.Event()

    def listener() -> None:
        inside.set()
        let_go.wait(60)

    registry.on_change(listener)
    yaml_dump({"standard": "acme", "mappings": {}}, tmp_path / "acme" / "_default.yaml")

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            watcher = pool.submit(registry.check_for_change)
            assert inside.wait(60)
            # What a write does once its file is down, which the watcher has just seen.
            writer = pool.submit(registry.check_for_change)
            returned, _ = wait([writer], timeout=0.5)
        finally:
            let_go.set()

    assert not returned
    assert (watcher.result(), writer.result()) == (True, False)
    registry.close()


def test_a_write_succeeds_beside_a_map_with_keys_of_two_types(tmp_path):
    registry = FieldMapRegistry(tmp_path, refresh_interval=0, shipped_directory=tmp_path / "none")
    seen: list[str] = []
    registry.on_change(lambda: seen.append("changed"))
    odd = tmp_path / "acme" / "odd.yaml"
    odd.parent.mkdir(parents=True)
    odd.write_text("standard: acme\nmappings: {4688: a, User: b}\n", encoding="utf-8")

    registry.save_map(FieldMap(standard="acme", mappings={"who": "user_name"}))

    assert seen == ["changed"]
    registry.close()


def test_a_shipped_file_is_parsed_again_only_when_its_bytes_change(tmp_path):
    shipped = tmp_path / "shipped" / "acme" / "_default.yaml"
    shipped.parent.mkdir(parents=True)
    text = "standard: acme\nmappings: {who: user_name}\nsigma: {windows: [{fields: {a: b}}]}\n"
    shipped.write_text(text, encoding="utf-8")
    registry = FieldMapRegistry("", shipped_directory=tmp_path / "shipped")

    parsed = registry._in_force("acme")
    registry.get_map("acme").mappings.clear()
    present(registry.document("acme")).clear()
    registry.rule_steps("acme")["windows"].clear()

    assert registry._in_force("acme") is parsed
    assert registry.get_map("acme").mappings == {"who": "user_name"}
    assert present(registry.document("acme"))["mappings"] == {"who": "user_name"}
    assert len(registry.rule_steps("acme")["windows"]) == 1

    shipped.write_text(text.replace("user_name", "host_name"), encoding="utf-8")

    assert registry.get_map("acme").mappings == {"who": "host_name"}
    assert present(registry.document("acme"))["mappings"] == {"who": "host_name"}


def test_a_write_tells_the_listeners_before_it_returns(tmp_path):
    registry = FieldMapRegistry(tmp_path, refresh_interval=0, shipped_directory=tmp_path / "none")
    seen: list[str] = []
    registry.on_change(lambda: seen.append("changed"))

    registry.save_map(FieldMap(standard="acme", mappings={"who": "user_name"}))
    assert seen == ["changed"]

    registry.delete_map("acme")
    assert seen == ["changed", "changed"]
    registry.close()


def test_a_registry_with_no_operator_directory_takes_no_write(tmp_path):
    registry = FieldMapRegistry("", refresh_interval=0)

    assert registry.writable is False
    assert registry.get_map("ecs").mappings
    with pytest.raises(FieldMapReadOnlyError):
        registry.save_map(FieldMap(standard="acme", mappings={"who": "user_name"}))
    with pytest.raises(FieldMapReadOnlyError):
        registry.delete_map("ecs")
    registry.close()
