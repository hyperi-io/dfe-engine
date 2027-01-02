#  Project:      dfe-engine
#  File:         tests/unit/test_orgs/test_lifecycle.py
#  Purpose:      Unit tests for OrgLifecycleManager
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Unit tests for OrgLifecycleManager.

Uses a real OrgRegistry backed by tmp_path. The HyperDX client is passed as None
- the non-fatal pattern means those operations skip when it is absent.
Per-org ClickHouse isolation moved to governance.ch.ChRbacReconciler (row
policies on _org_id), so the lifecycle manager no longer touches ClickHouse.
"""

import asyncio
import errno
import fcntl
import json
import threading

import httpx2
import pytest
from scalo.secrets import SecretsError

from dfe_engine.auth.groups import GroupStore
from dfe_engine.orgs import credential_lock
from dfe_engine.orgs.bound_records import OrgStores
from dfe_engine.orgs.lifecycle import OrgLifecycleManager
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.orgs.role_groups import (
    OrgRecordsLeftError,
    drop_org_role_groups,
    ensure_org_role_groups,
)
from dfe_engine.orgs.token_listeners import TokenListenerStore
from tests.support.present import present
from tests.unit.test_auth.factories import make_group_store


class FakeFork:
    """A HyperDX team as the fork holds it: an id and its connection list."""

    def __init__(self, team_id: str = "team-1") -> None:
        self._team_id = team_id
        self.connections: list[str] = []

    async def get_team(self):
        return {"_id": self._team_id, "name": "dfe"}

    async def ensure_connection(self, *, name, host, username, password="", port=None):
        self.connections.append(name)
        return "conn-1"

    async def create_connection(self, *, name, host, username, password="", port=None):
        self.connections.append(name)
        return "conn-1"


class RefusingFork(FakeFork):
    """A fork whose team lookup is refused with the URL, key and all, in the error text."""

    async def get_team(self):
        request = httpx2.Request("GET", "http://hyperdx.internal/api/team?key=hdx-secret")
        response = httpx2.Response(401, request=request)
        raise httpx2.HTTPStatusError(f"401 for {request.url}", request=request, response=response)


class TeamlessFork(FakeFork):
    """A fork that answers the team lookup with nothing."""

    async def get_team(self):
        return None


@pytest.fixture
def registry(tmp_path):
    return OrgRegistry(tmp_path / "orgs")


@pytest.fixture
def manager(registry):
    """Lifecycle manager with no HyperDX client (CH isolation is elsewhere now)."""
    return OrgLifecycleManager(registry, hyperdx_client=None)


@pytest.mark.asyncio
async def test_create_org_basic(manager, registry):
    org = await manager.create_org(
        "acme",
        org_ids=["acme", "acme-sub"],
        display_name="Acme Corp",
        admin_id="admin",
    )

    assert org.name == "acme"
    assert org.display_name == "Acme Corp"
    assert org.org_ids == ["acme", "acme-sub"]
    assert org.enabled is True

    stored = registry.get("acme")
    assert stored is not None
    assert stored.name == "acme"


@pytest.mark.asyncio
async def test_create_org_defaults(manager, registry):
    org = await manager.create_org("minimal", admin_id="admin")

    assert org.name == "minimal"
    assert org.org_ids == ["minimal"]
    assert org.display_name == ""


@pytest.mark.asyncio
async def test_create_org_duplicate_raises(manager):
    await manager.create_org("acme", admin_id="admin")
    with pytest.raises(ValueError, match="already exists"):
        await manager.create_org("acme", admin_id="admin")


@pytest.mark.asyncio
async def test_delete_org(manager, registry):
    await manager.create_org("acme", admin_id="admin")
    await manager.delete_org("acme", admin_id="admin")

    assert registry.get("acme") is None


@pytest.mark.asyncio
async def test_delete_org_not_found_raises(manager):
    with pytest.raises(KeyError):
        await manager.delete_org("nonexistent", admin_id="admin")


@pytest.mark.asyncio
async def test_create_org_leaves_the_team_without_a_connection(registry):
    """The team must reach the fork's own provisioning holding NO connection.

    The fork seeds exactly one per-org connection plus that team's sources, and it
    skips a team that already holds any connection - so an engine-written one
    leaves the first user with no working connection and no sources (#312, #206).
    """
    fork = FakeFork()
    manager = OrgLifecycleManager(registry, hyperdx_client=fork)  # ty: ignore[invalid-argument-type]  # a stand-in fork carrying only the calls this path makes

    org = await manager.create_org("acme", org_ids=["acme"], admin_id="admin")

    assert fork.connections == []
    assert "hyperdx_team_id" not in org.model_dump()


@pytest.mark.asyncio
async def test_a_refused_team_lookup_is_audited_by_class_and_status(registry, audit_events):
    manager = OrgLifecycleManager(registry, hyperdx_client=RefusingFork())  # ty: ignore[invalid-argument-type]  # a stand-in fork carrying only the calls this path makes

    await manager.create_org("acme", admin_id="admin")

    (event,) = [e for e in audit_events if e["event"] == "org.hyperdx.provision_failed"]
    assert (event["org_name"], event["error_type"], event["status"]) == (
        "acme",
        "HTTPStatusError",
        401,
    )
    assert "error" not in event
    assert "hdx-secret" not in json.dumps(audit_events)


@pytest.mark.asyncio
async def test_an_answer_with_no_team_is_audited_as_such(registry, audit_events):
    manager = OrgLifecycleManager(registry, hyperdx_client=TeamlessFork())  # ty: ignore[invalid-argument-type]  # a stand-in fork carrying only the calls this path makes

    await manager.create_org("acme", admin_id="admin")

    (event,) = [e for e in audit_events if e["event"] == "org.hyperdx.provision_failed"]
    assert (event["org_name"], event["reason"]) == ("acme", "no_team")


def _group_shapes(*, store) -> dict[str, tuple[list[str], str]]:
    """Every stored group's roles and scope, by name."""
    return {group.name: (group.roles, group.scope) for group in store.list()}


@pytest.mark.asyncio
async def test_create_org_makes_its_admin_and_viewer_groups(registry, tmp_path):
    groups = make_group_store(directory=tmp_path / "groups")
    manager = OrgLifecycleManager(registry, stores=OrgStores(groups=groups), hyperdx_client=None)
    await manager.create_org("acme", admin_id="admin")
    assert _group_shapes(store=groups) == {
        "acme-admins": (["org_admin"], "org:acme"),
        "acme-viewers": (["org_viewer"], "org:acme"),
    }


@pytest.mark.asyncio
async def test_a_create_whose_groups_fail_can_be_sent_again(registry, tmp_path, monkeypatch):
    groups = make_group_store(directory=tmp_path / "groups")
    manager = OrgLifecycleManager(registry, stores=OrgStores(groups=groups), hyperdx_client=None)
    real = GroupStore.create

    def full(self, name, *args, **kwargs):
        if name == "acme-viewers":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, name, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(GroupStore, "create", full)
        with pytest.raises(OSError, match="No space left"):
            await manager.create_org("acme", admin_id="admin")

    await manager.create_org("acme", admin_id="admin")

    assert sorted(_group_shapes(store=groups)) == ["acme-admins", "acme-viewers"]


@pytest.mark.asyncio
async def test_a_create_that_dies_at_the_record_leaves_no_group(registry, tmp_path, monkeypatch):
    groups = make_group_store(directory=tmp_path / "groups")
    manager = OrgLifecycleManager(registry, stores=OrgStores(groups=groups), hyperdx_client=None)

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(registry, "create", full)
    with pytest.raises(OSError, match="No space left"):
        await manager.create_org("acme", admin_id="admin")

    assert groups.list() == []


@pytest.mark.asyncio
async def test_delete_org_drops_its_groups_and_keeps_anothers(registry, tmp_path):
    groups = make_group_store(directory=tmp_path / "groups")
    manager = OrgLifecycleManager(registry, stores=OrgStores(groups=groups), hyperdx_client=None)
    await manager.create_org("acme", admin_id="admin")
    await manager.create_org("globex", admin_id="admin")
    groups.add_member("acme-viewers", "kim")
    await manager.delete_org("acme", admin_id="admin")
    left = (sorted(_group_shapes(store=groups)), registry.get("acme"))
    assert left == (["globex-admins", "globex-viewers"], None)


@pytest.mark.asyncio
async def test_a_refused_delete_keeps_the_orgs_groups_and_members(registry, tmp_path, monkeypatch):
    groups = make_group_store(directory=tmp_path / "groups")
    manager = OrgLifecycleManager(registry, stores=OrgStores(groups=groups), hyperdx_client=None)
    await manager.create_org("acme", admin_id="admin")
    groups.add_member("acme-viewers", "kim")
    before = _group_shapes(store=groups)

    def refuse(*_args, **_kwargs):
        raise SecretsError("the secrets backend refused")

    monkeypatch.setattr(registry, "delete", refuse)
    with pytest.raises(SecretsError):
        await manager.delete_org("acme", admin_id="admin")

    members = present(groups.get("acme-viewers")).members
    assert (_group_shapes(store=groups), members) == (before, ["kim"])


@pytest.mark.asyncio
async def test_create_org_waits_for_a_secret_sync_off_the_event_loop(registry, manager):
    def sync() -> None:
        with registry.bearer_lock:
            pass

    registry.on_change(sync)
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with registry.bearer_lock:
            holding.set()
            # Bounded, so a create that blocks the loop fails here instead of hanging.
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    holding.wait(5)

    created = asyncio.create_task(manager.create_org("acme", admin_id="admin"))
    await asyncio.sleep(0)
    waiting = not created.done()
    release.set()
    org = await created
    holder.join(5)

    assert (waiting, org.name) == (True, "acme")


@pytest.mark.asyncio
async def test_a_delete_clears_an_id_added_while_it_ran(tmp_path, registry, monkeypatch):
    cleared: list[tuple[str, str]] = []
    stores = OrgStores(
        groups=make_group_store(directory=tmp_path / "groups"),
        registry=registry,
        clear_saved=lambda scope, scope_id: cleared.append((scope, scope_id)),
    )
    manager = OrgLifecycleManager(registry, hyperdx_client=None, stores=stores)
    registry.create("acme")
    real = registry.delete

    def delete(name, **kwargs):
        if registry.get(name).org_ids == ["acme"]:
            registry.update(name, org_ids=["acme", "acme-eu"])
        real(name, **kwargs)

    monkeypatch.setattr(registry, "delete", delete)

    await manager.delete_org("acme", admin_id="admin")

    assert registry.get("acme") is None
    assert ("org", "acme-eu") in cleared
    assert registry.deletes.names() == []


def _unseen(_fd, _path):
    raise OSError(errno.ESTALE, "stale file handle")


def _replaced(_fd, _path):
    return False


@pytest.mark.parametrize("named", [_unseen, _replaced])
def test_a_lock_file_that_cannot_be_kept_ends_as_a_lock_error(tmp_path, monkeypatch, named):
    monkeypatch.setattr(credential_lock, "still_named", named)
    lock = credential_lock.CredentialLock(tmp_path / ".lock", timeout_seconds=0.2)

    with pytest.raises(credential_lock.CredentialLockError), lock:
        pass


def test_a_listener_change_waits_for_the_one_writing_the_plain_list(tmp_path):
    store = TokenListenerStore(config_dir=tmp_path, crud=None)
    store.require({"http"})
    [lock] = tmp_path.rglob(".*.lock")
    adding = threading.Thread(target=store.require, args=({"grpc"},))

    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        adding.start()
        adding.join(0.2)
        waited = adding.is_alive()
    adding.join(5)

    assert waited
    assert store.get() == {"http", "grpc"}


def test_a_rejected_delete_of_an_org_role_group_keeps_its_members(tmp_path):
    groups = GroupStore(tmp_path / "groups")
    ensure_org_role_groups(group_store=groups, org="acme")
    groups.add_member("acme-admins", "kim")
    marks = tmp_path / "groups" / ".deleting"
    marks.mkdir(exist_ok=True)
    (marks / "acme-admins").write_bytes(b"\xff")

    with pytest.raises(OrgRecordsLeftError):
        drop_org_role_groups(group_store=groups, org="acme")

    assert present(groups.get("acme-admins")).members == ["kim"]
