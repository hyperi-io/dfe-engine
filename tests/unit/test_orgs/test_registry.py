#  Project:      dfe-engine
#  File:         tests/unit/test_orgs/test_registry.py
#  Purpose:      Tests for YAML-backed OrgRegistry
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import fcntl
import inspect
import os
import re
import time
import typing
from pathlib import Path
from threading import Thread

import pytest

from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.orgs import registry as registry_module
from dfe_engine.orgs.home import PLAIN_FILE
from dfe_engine.orgs.models import UNASSIGNED_REFUSAL, HomeOrgError, Org
from dfe_engine.orgs.registry import (
    OrgIdsMovedError,
    OrgRegistry,
    UnreadableOrgError,
)
from tests.support.present import present
from tests.unit.test_orgs.factories import make_home_org_store, make_org_registry

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path):
    """OrgRegistry backed by a temporary directory."""
    return OrgRegistry(tmp_path / "orgs")


# ---------------------------------------------------------------------------
# OrgRegistry.create
# ---------------------------------------------------------------------------


class TestCreate:
    def test_create_returns_org(self, registry):
        org = registry.create("acme")
        assert isinstance(org, Org)
        assert org.name == "acme"

    def test_create_with_org_ids(self, registry):
        org = registry.create("acme", org_ids=["acme", "acme-sub"])
        assert org.org_ids == ["acme", "acme-sub"]

    def test_create_with_display_name(self, registry):
        org = registry.create("acme", display_name="Acme Corp")
        assert org.display_name == "Acme Corp"

    def test_create_default_enabled(self, registry):
        org = registry.create("acme")
        assert org.enabled is True

    def test_create_takes_its_name_as_its_id_by_default(self, registry):
        org = registry.create("acme")
        assert org.org_ids == ["acme"]

    def test_create_duplicate_raises(self, registry):
        registry.create("acme")
        with pytest.raises(ValueError, match="acme"):
            registry.create("acme")

    @pytest.mark.parametrize("name", ["../escape", "a/b", ".hidden", "", "has space"])
    def test_create_rejects_name_that_is_not_a_filename_stem(self, name, registry, tmp_path):
        with pytest.raises(ValueError, match="Invalid org name"):
            registry.create(name=name)
        assert list(tmp_path.rglob("*.yaml")) == []

    @pytest.mark.parametrize("name", ["acme", "Acme-Corp_2", "acme.prod", "7eleven"])
    def test_create_accepts_valid_name(self, name, registry):
        assert registry.create(name=name).name == name

    def test_create_sets_timestamps(self, registry):
        org = registry.create("acme")
        assert org.created_at != ""
        assert org.updated_at != ""

    def test_create_writes_yaml_file(self, registry, tmp_path):
        registry.create("acme")
        yaml_file = tmp_path / "orgs" / "acme.yaml"
        assert yaml_file.exists()

    def test_create_name_not_in_yaml(self, registry, tmp_path):
        """Name is the filename stem -- NOT stored inside the YAML."""
        registry.create("acme")
        yaml_file = tmp_path / "orgs" / "acme.yaml"
        content = yaml_file.read_text()
        # "name:" as a top-level YAML key should not appear. display_name is fine
        lines = content.strip().splitlines()
        top_keys = [line.split(":")[0] for line in lines if not line.startswith(" ")]
        assert "name" not in top_keys

    def test_create_creates_dir_if_not_exists(self, tmp_path):
        nested = tmp_path / "deep" / "nested" / "orgs"
        reg = OrgRegistry(nested)
        reg.create("acme")
        assert (nested / "acme.yaml").exists()

    def test_create_refuses_a_tenant_id_another_org_already_declares(self, registry):
        registry.create("acme", org_ids=["t-acme-1", "t-acme-2"])

        with pytest.raises(ValueError, match="acme"):
            registry.create("beta", org_ids=["t-acme-1"])
        assert registry.get("beta") is None

    def test_create_refuses_a_tenant_id_equal_to_another_orgs_name(self, registry):
        registry.create("acme")

        with pytest.raises(ValueError, match="acme"):
            registry.create("beta", org_ids=["acme"])
        assert registry.get("beta") is None

    def test_create_refuses_a_name_equal_to_another_orgs_tenant_id(self, registry):
        registry.create("acme", org_ids=["t-acme-1"])

        with pytest.raises(ValueError, match="acme"):
            registry.create("t-acme-1")
        assert registry.get("t-acme-1") is None

    def test_create_allows_an_org_to_keep_its_own_name_among_its_tenant_ids(self, registry):
        org = registry.create("acme", org_ids=["acme", "acme-sub"])
        assert org.org_ids == ["acme", "acme-sub"]


# ---------------------------------------------------------------------------
# OrgRegistry.get
# ---------------------------------------------------------------------------


class TestGet:
    def test_get_existing_returns_org(self, registry):
        registry.create("acme")
        org = registry.get("acme")
        assert org is not None
        assert org.name == "acme"

    def test_get_nonexistent_returns_none(self, registry):
        result = registry.get("nobody")
        assert result is None

    def test_get_name_from_filename_not_yaml(self, registry):
        """Name must come from the filename stem, not YAML content."""
        registry.create("acme")
        org = registry.get("acme")
        assert org.name == "acme"

    def test_get_preserves_org_ids(self, registry):
        registry.create("acme", org_ids=["acme", "acme-sub"])
        org = registry.get("acme")
        assert org.org_ids == ["acme", "acme-sub"]

    def test_get_preserves_enabled_state(self, registry):
        registry.create("acme")
        registry.update("acme", enabled=False)
        org = registry.get("acme")
        assert org.enabled is False

    def test_get_preserves_display_name(self, registry):
        registry.create("acme", display_name="Acme Corp")
        org = registry.get("acme")
        assert org.display_name == "Acme Corp"


# ---------------------------------------------------------------------------
# OrgRegistry.list
# ---------------------------------------------------------------------------


class TestList:
    def test_list_empty_returns_empty(self, registry):
        assert registry.list() == []

    def test_list_single_org(self, registry):
        registry.create("acme")
        orgs = registry.list()
        assert len(orgs) == 1
        assert orgs[0].name == "acme"

    def test_list_multiple_orgs(self, registry):
        registry.create("charlie-co")
        registry.create("acme")
        registry.create("beta-inc")
        orgs = registry.list()
        assert len(orgs) == 3
        names = {o.name for o in orgs}
        assert names == {"acme", "beta-inc", "charlie-co"}

    def test_list_returns_org_objects(self, registry):
        registry.create("acme")
        for org in registry.list():
            assert isinstance(org, Org)


# ---------------------------------------------------------------------------
# OrgRegistry.update
# ---------------------------------------------------------------------------


class TestUpdate:
    def test_update_display_name(self, registry):
        registry.create("acme")
        org = registry.update("acme", display_name="Acme Corporation")
        assert org.display_name == "Acme Corporation"

    def test_update_org_ids(self, registry):
        registry.create("acme", org_ids=["acme"])
        org = registry.update("acme", org_ids=["acme", "acme-sub", "acme-new"])
        assert org.org_ids == ["acme", "acme-sub", "acme-new"]

    def test_update_disable_org(self, registry):
        registry.create("acme")
        org = registry.update("acme", enabled=False)
        assert org.enabled is False

    def test_update_enable_org(self, registry):
        registry.create("acme")
        registry.update("acme", enabled=False)
        org = registry.update("acme", enabled=True)
        assert org.enabled is True

    def test_update_returns_org(self, registry):
        registry.create("acme")
        result = registry.update("acme", enabled=False)
        assert isinstance(result, Org)
        assert result.enabled is False

    def test_update_persists_to_disk(self, registry):
        registry.create("acme")
        registry.update("acme", enabled=False, display_name="Updated")
        org = registry.get("acme")
        assert org.enabled is False
        assert org.display_name == "Updated"

    def test_update_nonexistent_raises(self, registry):
        with pytest.raises(KeyError, match="nobody"):
            registry.update("nobody", enabled=False)

    def test_update_updates_timestamp(self, registry):
        registry.create("acme")
        time.sleep(0.01)
        updated = registry.update("acme", enabled=True)
        assert updated.updated_at != ""

    def test_update_refuses_a_tenant_id_another_org_already_declares(self, registry):
        registry.create("acme", org_ids=["t-acme-1"])
        registry.create("beta", org_ids=["t-beta-1"])

        with pytest.raises(ValueError, match="acme"):
            registry.update("beta", org_ids=["t-acme-1"])
        assert registry.get("beta").org_ids == ["t-beta-1"]

    def test_update_refuses_a_tenant_id_equal_to_another_orgs_name(self, registry):
        registry.create("acme")
        registry.create("beta")

        with pytest.raises(ValueError, match="acme"):
            registry.update("beta", org_ids=["acme"])

    def test_update_allows_an_org_to_keep_its_own_name_among_its_tenant_ids(self, registry):
        registry.create("acme")
        org = registry.update("acme", org_ids=["acme", "acme-new"])
        assert org.org_ids == ["acme", "acme-new"]


# ---------------------------------------------------------------------------
# OrgRegistry.delete
# ---------------------------------------------------------------------------


class TestDelete:
    def test_delete_removes_org(self, registry):
        registry.create("acme")
        registry.delete("acme")
        assert registry.get("acme") is None

    def test_delete_removes_file(self, registry, tmp_path):
        registry.create("acme")
        yaml_file = tmp_path / "orgs" / "acme.yaml"
        assert yaml_file.exists()
        registry.delete("acme")
        assert not yaml_file.exists()

    def test_delete_nonexistent_raises(self, registry):
        with pytest.raises(KeyError, match="nobody"):
            registry.delete("nobody")

    def test_delete_does_not_affect_other_orgs(self, registry):
        registry.create("acme")
        registry.create("beta")
        registry.delete("acme")
        assert registry.get("beta") is not None
        assert len(registry.list()) == 1


@pytest.fixture
def homed_registry(tmp_path: Path) -> OrgRegistry:
    """A registry holding ``acme``, named as your org, and an ordinary org called ``default``."""
    registry = make_org_registry(
        home=make_home_org_store(config_dir=tmp_path), path=tmp_path / "orgs"
    )
    registry.create("acme")
    registry.create("default", org_ids=["default"])
    present(registry.home).set(actor="admin", name="acme")
    return registry


class TestUnassignedTenant:
    @pytest.mark.parametrize(
        ("name", "org_ids"),
        [("unassigned", None), ("zeta", ["zeta", "unassigned"])],
        ids=["as_a_name", "as_a_tenant_id"],
    )
    def test_rejects_a_create(self, registry: OrgRegistry, name: str, org_ids: list[str] | None):
        with pytest.raises(ValueError, match=re.escape(UNASSIGNED_REFUSAL)):
            registry.create(name, org_ids=org_ids)

    def test_rejects_an_update(self, registry: OrgRegistry):
        registry.create("acme")
        with pytest.raises(ValueError, match=re.escape(UNASSIGNED_REFUSAL)):
            registry.update("acme", org_ids=["acme", "unassigned"])

    def test_a_stored_org_holding_it_is_unreadable(self, registry: OrgRegistry, tmp_path: Path):
        registry.create("acme")
        registry.create("zeta")
        path = tmp_path / "orgs" / "zeta.yaml"
        path.write_text(path.read_text().replace("- zeta", "- unassigned"), encoding="utf-8")

        orgs, unreadable = registry.snapshot()

        assert ([org.name for org in orgs], unreadable) == (["acme"], {"zeta"})


class TestRefuseHomeDelete:
    def test_rejects(self, homed_registry: OrgRegistry):
        message = "Org 'acme' is your organisation: name another one as yours before deleting it"
        with pytest.raises(HomeOrgError, match=message):
            homed_registry.delete("acme")

    def test_rejects_while_the_doc_is_unreadable(self, homed_registry: OrgRegistry, tmp_path: Path):
        (tmp_path / PLAIN_FILE).write_text("name: [acme]\n", encoding="utf-8")
        message = (
            "Your organisation cannot be read, so no org is deleted or disabled until "
            "PUT /api/v1/system/organisation replaces its doc"
        )
        with pytest.raises(HomeOrgError, match=re.escape(message)):
            homed_registry.delete("default")

    def test_an_org_named_default_deletes(self, homed_registry: OrgRegistry):
        homed_registry.delete("default")
        assert homed_registry.get("default") is None


class TestRefuseHomeUpdate:
    def test_rejects(self, homed_registry: OrgRegistry):
        message = "Org 'acme' is your organisation and cannot be disabled"
        with pytest.raises(HomeOrgError, match=message):
            homed_registry.update("acme", enabled=False)

    def test_accepts(self, homed_registry: OrgRegistry):
        homed_registry.update("acme", display_name="Acme", org_ids=["acme-prod"])
        assert present(homed_registry.get("acme")).org_ids == ["acme-prod"]

    def test_an_org_named_default_disables(self, homed_registry: OrgRegistry):
        homed_registry.update("default", enabled=False)
        assert present(homed_registry.get("default")).enabled is False


class TestANameThatIsAPath:
    """Every lookup joins the name onto the orgs directory, so one must not climb out."""

    NAME = "../elsewhere/outside"

    @pytest.fixture
    def outside(self, tmp_path):
        OrgRegistry(tmp_path / "elsewhere").create("outside", display_name="Not an org here")
        return tmp_path / "elsewhere" / "outside.yaml"

    def test_get_finds_nothing(self, registry, outside):
        assert registry.get(self.NAME) is None

    def test_update_leaves_the_file_alone(self, registry, outside):
        before = outside.read_text()

        with pytest.raises(KeyError):
            registry.update(self.NAME, display_name="rewritten")

        assert outside.read_text() == before

    def test_delete_leaves_the_file_alone(self, registry, outside):
        with pytest.raises(KeyError):
            registry.delete(self.NAME)

        assert outside.exists()

    def test_a_link_out_of_the_directory_is_not_followed(self, registry, outside):
        # The name is a valid org name, and its file links to one outside the store.
        (registry._dir / "linked.yaml").symlink_to(outside)

        assert registry.get("linked") is None
        with pytest.raises(KeyError):
            registry.update("linked", display_name="rewritten")
        assert "rewritten" not in outside.read_text()


# ---------------------------------------------------------------------------
# on_change
# ---------------------------------------------------------------------------


class TestOnChange:
    def test_every_write_tells_the_listener(self, registry):
        """Create, update and delete each land a call, after the write is on disk."""
        seen: list[list[str]] = []
        registry.on_change(lambda: seen.append([o.name for o in registry.list()]))

        registry.create("acme")
        registry.update("acme", display_name="Acme")
        registry.delete("acme")

        assert seen == [["acme"], ["acme"], []]

    def test_a_refused_write_tells_nobody(self, registry):
        calls: list[None] = []
        registry.on_change(lambda: calls.append(None))
        registry.create("acme")

        with pytest.raises(ValueError):
            registry.create("acme")
        with pytest.raises(KeyError):
            registry.update("nobody", display_name="x")
        with pytest.raises(KeyError):
            registry.delete("nobody")

        assert len(calls) == 1

    def test_a_listener_that_raises_does_not_fail_the_write(self, registry):
        def broken() -> None:
            raise RuntimeError("listener down")

        calls: list[None] = []
        registry.on_change(broken)
        registry.on_change(lambda: calls.append(None))

        org = registry.create("acme")

        assert org.name == "acme"
        assert registry.get("acme") is not None
        assert len(calls) == 1


@pytest.mark.parametrize(
    "method",
    [name for name, value in vars(OrgRegistry).items() if inspect.isfunction(value)],
)
def test_every_method_annotation_evaluates(method):
    """The class defines ``list``, so an annotation naming the builtin must not resolve to it."""
    hints = typing.get_type_hints(getattr(OrgRegistry, method))

    assert "return" in hints


class TestBadFiles:
    def test_a_file_that_keeps_failing_is_not_parsed_on_every_read(self, registry, monkeypatch):
        registry.create("acme")
        bad = registry._dir / "beta.yaml"
        bad.write_text("a: [", encoding="utf-8")
        parsed: list[str] = []
        real = registry_module.yaml_load_cached

        def load(path):
            parsed.append(path.name)
            return real(path)

        monkeypatch.setattr(registry_module, "yaml_load_cached", load)
        for _ in range(5):
            assert registry.unreadable() == {"beta"}
        assert parsed.count("beta.yaml") == 2

        bad.write_text("a: ]", encoding="utf-8")
        for _ in range(5):
            assert registry.unreadable() == {"beta"}
        assert parsed.count("beta.yaml") == 3

        acme = (registry._dir / "acme.yaml").read_text(encoding="utf-8")
        bad.write_text(acme.replace("- acme", "- beta"), encoding="utf-8")
        assert registry.unreadable() == frozenset()

    @pytest.mark.parametrize("cut_before", ["org_ids:", "enabled:", "created_at:", "updated_at:"])
    def test_a_file_cut_short_of_a_field_is_broken(self, registry, cut_before):
        """What is left still parses, and would sign a disabled org back in."""
        registry.create("acme")
        registry.update("acme", enabled=False)
        path = registry._dir / "acme.yaml"
        raw = path.read_bytes()
        path.write_bytes(raw[: raw.index(cut_before.encode())])

        assert registry.unreadable() == {"acme"}
        with pytest.raises(UnreadableOrgError):
            registry.get("acme")

    def test_two_orgs_claiming_one_id_are_both_closed(self, registry, monkeypatch):
        registry.create("home")
        registry.create("acme", org_ids=["t-1"])
        errors: list[dict] = []
        monkeypatch.setattr(
            registry_module.logger, "error", lambda _message, **fields: errors.append(fields)
        )
        # Written past the create, which refuses the clash.
        registry._write(registry._path("beta"), Org(name="beta", org_ids=["t-1"]))

        for _ in range(2):
            orgs, unreadable = registry.snapshot()
            assert [org.name for org in orgs] == ["home"]
            assert unreadable == {"acme", "beta"}
        for name in ("acme", "beta"):
            with pytest.raises(UnreadableOrgError):
                registry.get(name)
        assert errors == [{"orgs": ["acme", "beta"], "tenant_ids": ["t-1"]}]

        registry._write(registry._path("beta"), Org(name="beta", org_ids=["t-2"]))
        assert registry.unreadable() == frozenset()
        assert present(registry.get("acme")).org_ids == ["t-1"]

    def test_a_name_that_is_anothers_tenant_id_closes_neither(self, registry):
        registry.create("acme", org_ids=["t-acme"])
        registry._write(registry._path("t-acme"), Org(name="t-acme", org_ids=["other"]))
        assert registry.unreadable() == frozenset()


def _gone(registry: OrgRegistry) -> None:
    registry.delete("acme")


def _made_again(registry: OrgRegistry) -> None:
    registry.delete("acme")
    registry.create("acme")


def _ids_moved(registry: OrgRegistry) -> None:
    registry.update("acme", org_ids=["acme", "acme-eu"])


@pytest.mark.parametrize(
    ("meanwhile", "refusal"),
    [(_gone, KeyError), (_made_again, KeyError), (_ids_moved, OrgIdsMovedError)],
)
def test_a_delete_removes_only_the_org_its_caller_read(registry, meanwhile, refusal):
    read = registry.create("acme")
    meanwhile(registry)
    kept = registry.get("acme")

    with pytest.raises(refusal):
        registry.delete("acme", read=read)

    assert registry.get("acme") == kept


def test_a_delete_another_one_beat_says_the_org_is_gone(registry, monkeypatch):
    registry.create("acme")
    real = registry.hold_listeners

    def hold(name, **kwargs):
        (registry._dir / "acme.yaml").unlink()
        return real(name, **kwargs)

    monkeypatch.setattr(registry, "hold_listeners", hold)

    with pytest.raises(KeyError):
        registry.delete("acme")


@pytest.mark.parametrize(
    "write",
    [
        lambda registry: registry.create("beta", org_ids=["beta", "t-old"]),
        lambda registry: registry.update("gamma", org_ids=["gamma", "t-old"]),
    ],
    ids=["create", "update"],
)
def test_an_id_a_delete_mark_notes_is_not_given_out(registry, write):
    registry.create("gamma")
    with registry.deletes.marking("acme", ["t-old"]):
        pass

    with pytest.raises(SavedObjectsLeftError):
        write(registry)


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory of any mode")
def test_a_directory_that_cannot_be_listed_is_not_read_as_empty(registry):
    registry.create("acme")
    registry._dir.chmod(0o300)
    try:
        with pytest.raises(PermissionError):
            registry.list()
        assert registry.holds("acme")
    finally:
        registry._dir.chmod(0o700)


def test_two_delete_probes_at_once_see_no_delete(registry, monkeypatch):
    with registry.deleting("acme"):
        pass
    flock = fcntl.flock
    seen: list[bool] = []
    others: list[Thread] = []

    def flock_then_probe_again(held, how):
        flock(held, how)
        if how == fcntl.LOCK_EX | fcntl.LOCK_NB and not others:
            others.append(Thread(target=lambda: seen.append(registry.being_deleted("acme"))))
            others[0].start()
            others[0].join(0.5)

    monkeypatch.setattr(fcntl, "flock", flock_then_probe_again)
    first = registry.being_deleted("acme")
    others[0].join()

    assert (first, seen) == (False, [False])


def test_a_new_org_s_own_name_is_checked_when_it_is_given_other_ids(registry):
    with registry.deletes.marking("beta", ["gamma"]):
        pass

    with pytest.raises(SavedObjectsLeftError):
        registry.create("gamma", ["t-gamma"])
