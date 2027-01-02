#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_two_engines.py
#  Purpose:      Two engines on one config directory writing ingest credentials at once
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Ingest credential writes are safe with more than one engine on the config directory.

Each test runs one engine's write beside the other's, and checks that the records and the
bearer secrets match the answers.
"""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.orgs import credential_lock
from dfe_engine.orgs import lifecycle as lifecycle_module
from dfe_engine.orgs.credential_lock import CredentialLock, CredentialLockError
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.ingest_tokens import (
    bearer_secret_path,
    credential_secret_path,
    resync_bearer_tokens,
)
from dfe_engine.orgs.registry import OrgBoundError, OrgChangedError
from dfe_engine.source.registry import SourceRegistry
from tests.support.deploy_remote import seeded_remote
from tests.support.reauth import create_app_without_reauth
from tests.support.receiver_contract import mount_receiver

ORG = "/api/v1/orgs/acme"
AGENTS = f"{ORG}/ingest-credentials/agents"
# How long the first engine waits at the step the test names.
_BESIDE_SECONDS = 1.5
_JOIN_SECONDS = 60


class _Beside:
    """One engine's request, run on a thread beside the write under test."""

    def __init__(self, call: Callable[[], object]) -> None:
        self.result: object = None
        self._raised: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(call,))

    def _run(self, call: Callable[[], object]) -> None:
        try:
            self.result = call()
        except BaseException as exc:  # raised again by finish, on the test's thread
            self._raised = exc

    def start(self) -> None:
        """Start it, and wait for it for at most ``_BESIDE_SECONDS``."""
        self._thread.start()
        self._thread.join(timeout=_BESIDE_SECONDS)

    def finish(self):
        self._thread.join(timeout=_JOIN_SECONDS)
        assert not self._thread.is_alive()
        if self._raised is not None:
            raise self._raised
        return self.result


@pytest.fixture
def other(client, api_settings) -> Generator[TestClient]:
    """A second engine on the same config and secrets directories."""
    with TestClient(
        create_app_without_reauth(settings=api_settings), raise_server_exceptions=False
    ) as engine:
        yield engine


@pytest.fixture
def agents(client, admin_headers) -> str:
    """The token of credential ``agents``, owned by acme, beside a second org beta."""
    for name in ("acme", "beta"):
        resp = client.post("/api/v1/orgs", json={"name": name}, headers=admin_headers)
        assert resp.status_code == 201, resp.text
    resp = _create(client, admin_headers, "agents")
    assert resp.status_code == 201, resp.text
    return resp.json()["token"]


def _create(client, headers, name, **body):
    return client.put(
        f"{ORG}/ingest-credentials/{name}",
        json={"listeners": ["http"], **body},
        headers={**headers, "If-None-Match": "*"},
    )


def _create_second(client, headers):
    return _create(client, headers, "second")


def _rotate(client, headers):
    return client.post(f"{AGENTS}/rotate", headers=headers)


def _delete(client, headers):
    etag = client.get(AGENTS, headers=headers).headers["ETag"]
    return client.delete(AGENTS, headers={**headers, "If-Match": etag})


def _edit(client, headers, **body):
    read = client.get(AGENTS, headers=headers)
    if not read.is_success:  # A delete beside it can land first.
        return read
    return client.put(AGENTS, json=body, headers={**headers, "If-Match": read.headers["ETag"]})


def _edit_off(client, headers):
    return _edit(client, headers, listeners=["otlp"])


def _bind_beta(client, headers):
    return _edit(client, headers, listeners=["http"], orgs=["acme", "beta"])


def _disable(client, headers):
    return client.put(ORG, json={"enabled": False}, headers=headers)


def _delete_org(client, headers):
    return client.delete(ORG, headers=headers)


def _bearer(client) -> str:
    return client.app.state.dfe_secrets.get_or_none(bearer_secret_path("http")) or ""


def _record(client):
    return client.app.state.org_registry.ingest_credentials.get("agents")


def _record_path(client) -> Path:
    return Path(client.app.state.settings.config_dir) / "orgs/ingest-credentials/agents.yaml"


@pytest.mark.parametrize(
    "write",
    [_delete, _rotate, _edit_off, _disable, _delete_org, _create_second],
    ids=["delete", "rotate", "edit-off", "org-disabled", "org-deleted", "create"],
)
def test_a_write_beside_a_sync(client, other, admin_headers, agents, monkeypatch, write):
    secrets = other.app.state.dfe_secrets
    real = secrets.get_or_none
    read, go_on = threading.Event(), threading.Event()

    def slow(path):
        # The sync has compiled every line by the time it reads what a listener holds.
        if path == bearer_secret_path("http") and not read.is_set():
            read.set()
            assert go_on.wait(timeout=_JOIN_SECONDS)
        return real(path)

    monkeypatch.setattr(secrets, "get_or_none", slow)
    sync = threading.Thread(
        target=resync_bearer_tokens, args=(other.app.state.org_registry, secrets, None)
    )
    sync.start()
    assert read.wait(timeout=_JOIN_SECONDS)

    writing = _Beside(lambda: write(client, admin_headers))
    writing.start()
    go_on.set()
    answer = writing.finish()
    sync.join(timeout=_JOIN_SECONDS)

    assert answer.is_success, answer.text
    minted = answer.json().get("token") if answer.content else None
    if write is _create_second:
        assert _bearer(client) == f"agents:{agents}\nsecond:{minted}\n"
    else:
        assert agents not in _bearer(client)
        assert minted is None or minted in _bearer(client)


@pytest.mark.parametrize("beside", [_rotate, _bind_beta], ids=["rotate", "edit"])
def test_a_write_beside_a_delete(client, other, admin_headers, agents, monkeypatch, beside):
    path, real = _record_path(client), Path.unlink
    writing = _Beside(lambda: beside(other, admin_headers))
    started = []

    def unlink(self, *args, **kwargs):
        if self == path and not started:
            started.append(True)
            writing.start()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    deleted = _delete(client, admin_headers)
    answer = writing.finish()

    assert started
    assert deleted.status_code == 200, deleted.text
    assert answer.status_code in (404, 409, 412), answer.text
    assert _record(client) is None
    assert _bearer(client) == "\n"


@pytest.mark.parametrize("write", [_rotate, _bind_beta], ids=["rotate", "edit"])
def test_a_delete_beside_a_write(client, other, admin_headers, agents, monkeypatch, write):
    path, real = _record_path(client), os.replace
    deleting = _Beside(lambda: _delete(client, admin_headers))
    started = []

    def replace(source, target, **kwargs):
        if Path(target) == path and not started:
            started.append(True)
            deleting.start()
        return real(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    written = write(other, admin_headers)
    deleted = deleting.finish()

    assert started
    assert written.status_code == 200, written.text
    assert (deleted.status_code == 200) == (_record(client) is None), deleted.text
    if deleted.status_code == 200:
        assert _bearer(client) == "\n"
    else:
        assert deleted.status_code in (409, 412), deleted.text
        assert (written.json()["token"] or agents) in _bearer(client)


def test_a_rename_beside_a_disable(client, other, admin_headers, agents, monkeypatch):
    registry = other.app.state.org_registry
    real = registry.refuse_home_update

    def then_disabled(**kwargs):
        monkeypatch.setattr(registry, "refuse_home_update", real)
        real(**kwargs)
        assert _disable(client, admin_headers).status_code == 200

    monkeypatch.setattr(registry, "refuse_home_update", then_disabled)

    registry.update("acme", display_name="Renamed")

    org = client.app.state.org_registry.get("acme")
    assert (org.display_name, org.enabled) == ("Renamed", False)
    assert agents not in _bearer(client)


def test_a_rename_beside_an_org_delete(client, other, admin_headers, agents, monkeypatch):
    registry = other.app.state.org_registry
    real = registry.refuse_home_update

    def then_deleted(**kwargs):
        monkeypatch.setattr(registry, "refuse_home_update", real)
        real(**kwargs)
        assert _delete_org(client, admin_headers).status_code == 204

    monkeypatch.setattr(registry, "refuse_home_update", then_deleted)

    with pytest.raises(OrgChangedError):
        registry.update("acme", display_name="Renamed")

    assert client.app.state.org_registry.get("acme") is None


def test_an_edit_beside_a_bound_org_s_delete(client, other, admin_headers, agents, monkeypatch):
    credentials = client.app.state.org_registry.ingest_credentials
    real = credentials.put

    def once_beta_is_gone(*args, **kwargs):
        gone = other.delete("/api/v1/orgs/beta", headers=admin_headers)
        assert gone.status_code == 204, gone.text
        return real(*args, **kwargs)

    monkeypatch.setattr(credentials, "put", once_beta_is_gone)

    refused = _bind_beta(client, admin_headers)

    assert (refused.status_code, refused.json()["code"]) == (409, "conflict"), refused.text
    assert _record(client).orgs == ["acme"]


def test_an_org_delete_beside_an_edit_binding_it(client, other, admin_headers, agents, monkeypatch):
    registry = client.app.state.org_registry
    real = registry.hold_listeners

    def then_bound(*args, **kwargs):
        held = real(*args, **kwargs)
        assert _bind_beta(other, admin_headers).status_code == 200
        return held

    monkeypatch.setattr(registry, "hold_listeners", then_bound)

    with pytest.raises(OrgBoundError):
        registry.delete("beta")

    assert registry.get("beta") is not None


# Holds the lock the way another engine does, until its stdin closes or it is killed.
_HOLDER = """
import sys
from pathlib import Path
from dfe_engine.orgs.credential_lock import CredentialLock
with CredentialLock(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.read()
"""


@pytest.mark.parametrize("write", [_delete, _rotate, _create_second, _disable, _delete_org])
def test_a_write_is_503_while_another_engine_holds_the_lock_and_lands_once_it_dies(
    client, admin_headers, agents, monkeypatch, write
):
    registry = client.app.state.org_registry
    monkeypatch.setattr(registry.bearer_lock, "_timeout", 0.3)
    before, bearer = _record(client), _bearer(client)
    lock = Path(client.app.state.settings.config_dir) / "orgs/.ingest-credentials.lock"
    with subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    ) as holder:
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline() == "held\n"

            refused = write(client, admin_headers)

            assert refused.status_code == 503, refused.text
            assert (_record(client), _bearer(client)) == (before, bearer)
            assert registry.get("acme").enabled
            assert registry.ingest_credentials.get("second") is None
        finally:
            holder.kill()

    assert write(client, admin_headers).is_success


def test_a_lock_file_that_cannot_be_opened_refuses_the_write(client, admin_headers, agents):
    lock = Path(client.app.state.settings.config_dir) / "orgs/.ingest-credentials.lock"
    lock.unlink()
    lock.mkdir()

    refused = _delete(client, admin_headers)

    assert refused.status_code == 503, refused.text
    assert agents in _bearer(client)


class _Held:
    """The lock taken as another engine takes it, on a thread of its own."""

    def __init__(self, path: Path) -> None:
        self._lock = CredentialLock(path)
        self._go, self.taken = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        with self._lock:
            self.taken.set()
            self._go.wait(timeout=_JOIN_SECONDS)

    def take(self) -> None:
        self._thread.start()
        assert self.taken.wait(timeout=_JOIN_SECONDS)

    def release(self) -> None:
        self._go.set()
        self._thread.join(timeout=_JOIN_SECONDS)


def _taken_once_stored(client, monkeypatch) -> _Held:
    """Another engine takes the lock as soon as this one has stored a credential record."""
    registry = client.app.state.org_registry
    monkeypatch.setattr(registry.bearer_lock, "_timeout", 0.3)
    held = _Held(registry.bearer_lock._path)
    real = registry.ingest_credentials._changed

    def changed(name: str) -> None:
        if not held.taken.is_set():
            held.take()
        real(name)

    monkeypatch.setattr(registry.ingest_credentials, "_changed", changed)
    return held


def _quick_retries(client) -> None:
    client.app.state.mirror_retry._retry_initial = 0.05
    client.app.state.mirror_retry._retry_max = 0.05


def _before_the_lock(monkeypatch, registry, first: Callable[[], object]) -> None:
    """Run *first*, once, as *registry* goes to take the lock."""
    real = registry.bearer_lock._take

    def take(*args):
        monkeypatch.setattr(registry.bearer_lock, "_take", real)
        first()
        return real(*args)

    monkeypatch.setattr(registry.bearer_lock, "_take", take)


@pytest.mark.parametrize(
    ("beside", "adds", "status", "code"),
    [
        ("the source is deleted", True, 422, "invalid_binding"),
        ("the remote goes away", True, 503, "service_unavailable"),
        ("the remote goes away", False, 200, None),
    ],
    ids=["source-deleted", "remote-gone", "remote-gone-and-none-added"],
)
def test_an_edit_reads_the_sources_it_adds_as_the_remote_has_them(
    client,
    other,
    admin_headers,
    agents,
    sample_source,
    tmp_path,
    monkeypatch,
    beside,
    adds,
    status,
    code,
):
    mount_receiver(monkeypatch, tmp_path / "contract", "read")
    remote, branch = seeded_remote(tmp_path)
    ours, theirs = (
        GitCrud(
            GitopsRepo(
                local_path=str(tmp_path / name), repo_url=str(remote), branch=branch, push=True
            ),
            default_registry(),
        )
        for name in ("ours", "theirs")
    )
    monkeypatch.setitem(_registries, "source", SourceRegistry(crud=ours))
    for name in ("dns", "proxy", "web"):
        ours.put("sources", name, {**sample_source, "source": name}, "test")
    site = f"{ORG}/ingest-credentials/north"

    def write(*names: str, **condition: str):
        relay = {"writes": [{"org": "acme", "sources": list(names)}]}
        return client.put(site, json={"relay": relay}, headers={**admin_headers, **condition})

    made = write("dns", "proxy", **{"If-None-Match": "*"})
    assert made.status_code == 201, made.text
    client.app.state.gitcrud = ours

    def first() -> None:
        if beside == "the source is deleted":
            theirs.delete("sources", "web", "test")
        else:
            remote.rename(tmp_path / "moved.git")

    _before_the_lock(monkeypatch, client.app.state.org_registry, first)

    resp = write("dns", *(["web"] if adds else []), **{"If-Match": made.headers["ETag"]})

    assert (resp.status_code, resp.json().get("code")) == (status, code), resp.text
    stored = client.app.state.org_registry.ingest_credentials.get("north")
    assert stored.relay.writes[0].sources == (["dns", "proxy"] if adds else ["dns"])


def test_a_create_that_stalls_cannot_bring_back_a_disabled_org(client, other, monkeypatch):
    ra, rb = client.app.state.org_registry, other.app.state.org_registry
    real = rb._write
    stalled, go_on = threading.Event(), threading.Event()
    made: list[str] = []

    def late(path, org):
        monkeypatch.setattr(rb, "_write", real)
        stalled.set()
        assert go_on.wait(timeout=_JOIN_SECONDS)
        real(path, org)

    def create(registry, engine: str) -> None:
        try:
            registry.create("gamma")
        except ValueError:
            return
        made.append(engine)

    def create_and_disable() -> None:
        create(ra, "a")
        if "a" in made:
            ra.update("gamma", enabled=False)

    monkeypatch.setattr(rb, "_write", late)
    stalling = threading.Thread(target=create, args=(rb, "b"))
    stalling.start()
    assert stalled.wait(timeout=_JOIN_SECONDS)
    beside = _Beside(create_and_disable)
    beside.start()
    go_on.set()
    beside.finish()
    stalling.join(timeout=_JOIN_SECONDS)

    assert len(made) == 1
    assert ra.get("gamma").enabled is (made == ["b"])


@pytest.mark.parametrize("write", ["create", "update"])
def test_two_engines_cannot_give_two_orgs_one_tenant_id(client, other, monkeypatch, write):
    ra, rb = client.app.state.org_registry, other.app.state.org_registry
    if write == "update":
        ra.create("one")
        ra.create("two")
        first = lambda: ra.update("one", org_ids=["one", "shared"])  # noqa: E731
        second = lambda: rb.update("two", org_ids=["two", "shared"])  # noqa: E731
    else:
        first = lambda: ra.create("one", org_ids=["shared"])  # noqa: E731
        second = lambda: rb.create("two", org_ids=["shared"])  # noqa: E731
    _before_the_lock(monkeypatch, rb, first)

    with pytest.raises(ValueError, match="shared"):
        second()

    assert ra.unreadable() == frozenset()


def test_an_update_that_loses_a_tenant_id_to_another_engine_is_409(
    client, other, admin_headers, agents, monkeypatch
):
    theirs = other.app.state.org_registry
    _before_the_lock(
        monkeypatch,
        client.app.state.org_registry,
        lambda: theirs.update("beta", org_ids=["beta", "shared"]),
    )

    refused = client.put(ORG, json={"org_ids": ["acme", "shared"]}, headers=admin_headers)

    assert refused.status_code == 409, refused.text


def test_a_create_does_not_clear_what_another_engine_just_made(
    client, other, admin_headers, monkeypatch
):
    real = lifecycle_module.clear_earlier_org
    theirs: list[int] = []

    def make() -> None:
        made = client.post("/api/v1/orgs", json={"name": "gamma"}, headers=admin_headers)
        theirs.append(made.status_code)
        if made.status_code == 201:
            client.app.state.account_store.create("ann", "A-long-passphrase-1", org="gamma")

    beside = _Beside(make)

    def late(**kwargs):
        monkeypatch.setattr(lifecycle_module, "clear_earlier_org", real)
        beside.start()
        return real(**kwargs)

    monkeypatch.setattr(lifecycle_module, "clear_earlier_org", late)
    ours = other.post("/api/v1/orgs", json={"name": "gamma"}, headers=admin_headers)
    beside.finish()

    assert sorted([ours.status_code, *theirs]) == [201, 409], ours.text
    if theirs == [201]:
        assert client.app.state.account_store.get("ann") is not None


def test_left_credentials_stay_once_another_engine_has_made_the_org(client, other, monkeypatch):
    ra, rb = client.app.state.org_registry, other.app.state.org_registry
    credential = IngestCredential(
        name="left", org="gamma", orgs=["gamma"], default_org="gamma", listeners=["http"]
    )
    rb.ingest_credentials.put(credential, new=True)
    _before_the_lock(monkeypatch, rb, lambda: ra.create("gamma"))

    assert rb.remove_left_credentials("gamma") == []
    assert rb.ingest_credentials.get("left") is not None


def test_a_rotate_whose_syncs_time_out_is_synced_once_the_lock_is_free(
    client, admin_headers, agents, monkeypatch
):
    _quick_retries(client)
    held = _taken_once_stored(client, monkeypatch)

    rotated = _rotate(client, admin_headers)
    held.release()

    assert rotated.status_code == 200, rotated.text
    assert client.app.state.mirror_retry.wait_idle(30)
    assert agents not in _bearer(client)
    assert rotated.json()["token"] in _bearer(client)


def test_a_create_whose_put_back_times_out_leaves_no_live_token(
    client, admin_headers, agents, monkeypatch
):
    registry, secrets = client.app.state.org_registry, client.app.state.dfe_secrets
    client.app.state.mirror_retry._retry_initial = 30
    held = _taken_once_stored(client, monkeypatch)

    refused = _create_second(client, admin_headers)
    held.release()

    assert refused.status_code == 503, refused.text
    record = registry.ingest_credentials.get("second")
    assert secrets.get_or_none(credential_secret_path(record)) is None
    resync_bearer_tokens(registry, secrets, None)
    assert "second:" not in _bearer(client)

    _quick_retries(client)
    client.app.state.mirror_retry.retry()
    client.app.state.mirror_retry.request()
    assert client.app.state.mirror_retry.wait_idle(30)

    assert registry.ingest_credentials.get("second") is None
    assert _create_second(client, admin_headers).status_code == 201


@pytest.mark.parametrize("gone", ["removed", "moved aside"])
def test_a_lock_taken_on_a_replaced_file_is_taken_again(tmp_path, monkeypatch, gone):
    path = tmp_path / ".lock"
    first = _Held(path)
    first.take()
    ours = CredentialLock(path, timeout_seconds=10)
    inside, leave = threading.Event(), threading.Event()

    def hold() -> None:
        with ours:
            inside.set()
            leave.wait(timeout=_JOIN_SECONDS)

    refused, real = threading.Event(), credential_lock._locked

    def locked(fd: int) -> bool:
        got = real(fd)
        if not got:
            refused.set()
        return got

    monkeypatch.setattr(credential_lock, "_locked", locked)
    waiter = threading.Thread(target=hold)
    waiter.start()
    # The waiter has the old file open once it has been refused its lock.
    assert refused.wait(timeout=_JOIN_SECONDS)
    if gone == "removed":
        path.unlink()
    else:
        path.rename(tmp_path / ".lock.old")
    path.touch()
    first.release()
    assert inside.wait(timeout=_JOIN_SECONDS)
    try:
        with pytest.raises(CredentialLockError), CredentialLock(path, timeout_seconds=0.3):
            pass
    finally:
        leave.set()
        waiter.join(timeout=_JOIN_SECONDS)


def test_one_deadline_covers_the_wait_for_this_engine_and_the_other(tmp_path):
    path = tmp_path / ".lock"
    held = _Held(path)
    held.take()
    ours = CredentialLock(path, timeout_seconds=2)
    busy = threading.Event()

    def hold_ours() -> None:
        with ours._thread:
            busy.set()
            time.sleep(1)

    holder = threading.Thread(target=hold_ours)
    holder.start()
    assert busy.wait(timeout=_JOIN_SECONDS)
    began = time.monotonic()
    with pytest.raises(CredentialLockError, match="another engine held"), ours:
        pass
    waited = time.monotonic() - began
    holder.join(timeout=_JOIN_SECONDS)
    held.release()

    # A second deadline for the other engine's lock would make this 3 seconds.
    assert waited < 2.7


def test_left_work_that_raises_does_not_stop_the_rest(client):
    registry = client.app.state.org_registry
    registry.on_left = None
    ran: list[str] = []

    def refused() -> None:
        raise OSError("the file is read-only")

    registry.leave("first", refused)
    registry.leave("second", lambda: ran.append("second"))

    with pytest.raises(OSError, match="read-only"):
        registry.finish_left()

    assert ran == ["second"]
    assert registry.has_left


def test_an_id_another_engine_added_is_marked_when_an_update_drops_it(
    client, admin_headers, other, monkeypatch
):
    ra, rb = client.app.state.org_registry, other.app.state.org_registry
    body = {"name": "acme", "org_ids": ["t-one"]}
    assert client.post("/api/v1/orgs", json=body, headers=admin_headers).status_code == 201
    # Added between the read the request starts from and its write.
    _before_the_lock(monkeypatch, ra, lambda: rb.update("acme", org_ids=["t-one", "t-added"]))
    for engine in (client, other):  # Its background pass would finish the mark and remove it.
        assert engine.app.state.saved_objects_reconcile.close(_JOIN_SECONDS)

    resp = client.put(ORG, json={"org_ids": ["t-two"]}, headers=admin_headers)

    assert resp.status_code == 200, resp.text
    noted = (ra._dir / ".deleting" / "acme").read_text(encoding="utf-8").split()
    assert {"t-one", "t-added"} <= set(noted)
    assert ra.get("acme").org_ids == ["t-two"]
