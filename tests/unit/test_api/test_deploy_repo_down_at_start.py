#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_deploy_repo_down_at_start.py
#  Purpose:      The engine started before its deploy repo answers, then given one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A deploy repo that cannot be cloned at start is refused with 503 and taken up when it appears.

The forge is a path with no repo at it, and then a real bare repo at that path.
"""

import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from dulwich import porcelain
from dulwich.object_store import tree_lookup_path
from dulwich.objects import Commit
from dulwich.refs import Ref
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.auth import auth_settings
from dfe_engine.auth.accounts import AccountStore, hash_password
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo, GitopsUnavailableError
from dfe_engine.settings import GitopsSettings, SeedOrg
from dfe_engine.state_machines.setup import SetupContext
from tests.support.accounts import admin_on_its_own_password
from tests.support.deploy_remote import seeded_remote
from tests.support.engine_stack import ADMIN_PASSWORD, api_settings
from tests.support.reauth import create_app_without_reauth

_NO_CLICKHOUSE = {
    "host": "127.0.0.1",
    "port": 1,
    "username": "default",
    "password": "",
    "secure": False,
}
_RETRY_SECONDS = 0.1
_WITHIN_SECONDS = 30.0
_NEW_PASSWORD = "a-password-set-during-the-outage-1"
_OLD_PASSWORD = "a-password-from-before-the-outage-1"
_BREAKGLASS_PASSWORD = "a-break-glass-password-1"
_SOURCE = {
    "source": "lost-write",
    "match": {"field": "tags.collector.type", "value": "lost-write"},
    "header": {"type": "timeseries", "version": "1.0.0"},
    "schema_config": {"engine": "MergeTree"},
}
_STORED_AT = "config/sources/lost-write.yaml"

# Every route here needs the deploy repo, so each answers 503 without one.
_NEEDS_THE_REPO: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/api/v1/sources", None),
    ("GET", "/api/v1/hunts", None),
    ("GET", "/api/v1/apps", None),
    ("POST", "/api/v1/sources", _SOURCE),
    ("GET", "/api/v1/system/retention", None),
    ("PUT", "/api/v1/system/retention", {"default_ttl_days": None}),
    ("PUT", "/api/v1/system/retention", {"default_ttl_days": 7}),
    ("GET", "/api/v1/system/defaults", None),
    ("PATCH", "/api/v1/system/defaults", {"ttl_days": None}),
    ("PATCH", "/api/v1/system/defaults", {"engine": None}),
    ("PATCH", "/api/v1/system/defaults", {"common_header_type": None}),
    ("PATCH", "/api/v1/system/defaults", {"common_header_version": None}),
    ("GET", "/api/v1/gitops/auto-merge", None),
    ("PUT", "/api/v1/gitops/auto-merge", {"enabled": False}),
    ("PUT", "/api/v1/auth/accounts/me", {"name": "Changed In The Outage"}),
    (
        "POST",
        "/api/v1/auth/accounts/reset-password",
        {"current_password": ADMIN_PASSWORD, "new_password": _NEW_PASSWORD},
    ),
    (
        "POST",
        "/api/v1/auth/accounts/breakglass/reset-password",
        {"new_password": _NEW_PASSWORD},
    ),
]


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.rglob("*") if p.is_file())


def _eventually(condition: Callable[[], bool]) -> bool:
    """Whether *condition* comes true in time."""
    deadline = time.monotonic() + _WITHIN_SECONDS
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(_RETRY_SECONDS)
    return False


def _on_master(remote: Path, path: str) -> bool:
    with porcelain.open_repo_closing(str(remote)) as repo:
        commit = repo[repo.refs[Ref(b"refs/heads/master")]]
        assert isinstance(commit, Commit)
        try:
            tree_lookup_path(repo.get_object, commit.tree, path.encode())
        except KeyError:
            return False
        return True


def _push_file(remote: Path, work: Path, path: str, content: str) -> None:
    """Commit *content* at *path* on *remote*'s master, from a clone at *work*."""
    if work.exists():
        porcelain.pull(str(work), str(remote), b"refs/heads/master")
    else:
        porcelain.clone(str(remote), str(work))
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    porcelain.add(str(work), paths=[str(target)])
    porcelain.commit(str(work), message=b"test", author=b"t <t@t>", committer=b"t <t@t>")
    porcelain.push(str(work), str(remote), b"refs/heads/master")


@contextmanager
def _engine(
    tmp_path: Path, *, clone_dir_exists: bool = False, seed_orgs: tuple[str, ...] = ()
) -> Generator[tuple[TestClient, dict[str, str]]]:
    """A started engine whose forge is not there, and the admin's headers."""
    clone = tmp_path / "deploy"
    if clone_dir_exists:
        clone.mkdir()
    settings = api_settings(ch_params=_NO_CLICKHOUSE, database="dfe", tmp_path=tmp_path)
    settings.orgs.seed_orgs = [SeedOrg(name=name) for name in seed_orgs]
    settings.gitops = GitopsSettings(
        enabled=True,
        local_path=str(clone),
        repo_url=str(tmp_path / "forge" / "remote.git"),
        branch="master",
        mode="solo",
        attach_retry_seconds=_RETRY_SECONDS,
        attach_retry_max_seconds=_RETRY_SECONDS,
        converge_interval_seconds=_RETRY_SECONDS,
    )
    app = create_app_without_reauth(settings=settings)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            admin_on_its_own_password(app)
            yield client, _sign_in_as(client, "admin")
    finally:
        _registries.clear()


def _sign_in_as(
    client: TestClient, username: str, password: str = ADMIN_PASSWORD
) -> dict[str, str]:
    login = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _bring_the_forge_up(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    """Put the forge where the engine looks, whole, with *files* on its master."""
    building = tmp_path / "building"
    building.mkdir()
    remote, branch = seeded_remote(building)
    assert branch == "master"
    for path, content in (files or {}).items():
        _push_file(remote, tmp_path / "work", path, content)
    building.rename(tmp_path / "forge")
    return tmp_path / "forge" / "remote.git"


@pytest.mark.parametrize("clone_dir_exists", [False, True], ids=["no-dir", "empty-mount"])
def test_the_engine_takes_up_a_deploy_repo_that_appears_after_start(
    tmp_path: Path, clone_dir_exists: bool
):
    with _engine(tmp_path, clone_dir_exists=clone_dir_exists) as (client, headers):
        write = client.post("/api/v1/sources", headers=headers, json=_SOURCE)
        stored = _files(tmp_path / "sources") + _files(tmp_path / "hunts")

        remote = _bring_the_forge_up(tmp_path)

        # The startup seeds land in the remote once the engine has the clone.
        seeded = _eventually(lambda: _on_master(remote, "governance/actions"))
        written = client.post("/api/v1/sources", headers=headers, json=_SOURCE)
        pushed = _eventually(lambda: _on_master(remote, _STORED_AT))

    assert write.status_code == 503, write.text
    assert stored == []
    assert seeded
    assert written.status_code == 201, written.text
    assert pushed


def test_what_needs_the_repo_answers_503_and_changes_nothing(tmp_path: Path):
    with _engine(tmp_path) as (client, headers):
        cast("FastAPI", client.app).state.account_store.create("breakglass", _BREAKGLASS_PASSWORD)
        answers = [
            (method, path, body, client.request(method, path, headers=headers, json=body))
            for method, path, body in _NEEDS_THE_REPO
        ]
        answered = [
            client.get(f"/api/v1/system/{read}", headers=headers)
            for read in ("version", "deployment", "settings")
        ]
        setup = client.get("/api/v1/auth/setup-status")
        # Retiring the admin is recorded in the deploy repo, so it isn't offered without one.
        can_retire = SetupContext.from_app_state(cast("FastAPI", client.app).state).gitops_enabled
        me = client.get("/api/v1/auth/accounts/me", headers=headers)
        _sign_in_as(client, "admin")
        _sign_in_as(client, "breakglass", _BREAKGLASS_PASSWORD)
        for ask in (auth_settings.current, auth_settings.check_writable):
            with pytest.raises(GitopsUnavailableError):
                ask(cast("FastAPI", client.app).state.gitcrud)

    assert [(m, p, b, r.status_code) for m, p, b, r in answers] == [
        (m, p, b, 503) for m, p, b in _NEEDS_THE_REPO
    ]
    assert [r.status_code for r in answered] == [200, 200, 200]
    assert setup.status_code == 200, setup.text
    assert not can_retire
    assert me.json()["name"] != "Changed In The Outage"


def test_the_attach_does_what_start_does(tmp_path: Path):
    with _engine(tmp_path, seed_orgs=("acme",)) as (client, headers):
        # An account the repo carries, which the live store takes at attach.
        AccountStore(tmp_path / "carried").create("dana", _NEW_PASSWORD)
        dana = (tmp_path / "carried" / "dana.yaml").read_text(encoding="utf-8")
        _bring_the_forge_up(
            tmp_path,
            {
                "governance/settings/retention.yaml": "default_ttl_days: 7\n",
                "governance/rbac/accounts/dana.yaml": dana,
            },
        )
        attached = _eventually(
            lambda: client.get("/api/v1/sources", headers=headers).status_code == 200
        )
        retention = client.get("/api/v1/system/retention", headers=headers)
        store = cast("FastAPI", client.app).state.group_store
        groups = sorted(g.name for g in store.list() if g.scope == "org:acme")
        _sign_in_as(client, "dana", _NEW_PASSWORD)

    assert attached
    assert retention.json()["stored"] == 7, retention.text
    assert len(groups) == 2, groups


@pytest.mark.parametrize("username", ["breakglass", "dana"])
def test_a_password_the_attach_could_not_settle_is_settled_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, username: str
):
    def unreadable(*args: object, **kwargs: object) -> None:
        raise GitopsRemoteError("no route to the forge")

    AccountStore(tmp_path / "carried").create("dana", _NEW_PASSWORD)
    dana = (tmp_path / "carried" / "dana.yaml").read_text(encoding="utf-8")
    digest = hash_password(_NEW_PASSWORD)
    files = {
        "governance/settings/auth.yaml": f"breakglass:\n  password_hash: {digest}\n",
        "governance/rbac/accounts/dana.yaml": dana,
    }
    with _engine(tmp_path) as (client, headers), monkeypatch.context() as away:
        store = cast("FastAPI", client.app).state.account_store
        store.create(username, _OLD_PASSWORD)
        away.setattr(GitopsRepo, "review_branch_files", unreadable)
        _bring_the_forge_up(tmp_path, files)
        attached = _eventually(
            lambda: client.get("/api/v1/sources", headers=headers).status_code == 200
        )
        _sign_in_as(client, username, _OLD_PASSWORD)

        away.undo()
        settled = _eventually(lambda: store.verify_password(username, _NEW_PASSWORD))
        old = {"username": username, "password": _OLD_PASSWORD}
        refused = client.post("/api/v1/auth/login", json=old)
        _sign_in_as(client, username, _NEW_PASSWORD)

    assert attached
    assert settled
    assert refused.status_code == 401, refused.text


def test_a_write_that_meets_the_attach_waits_for_it_to_finish(tmp_path: Path):
    taking_up, may_finish = threading.Event(), threading.Event()

    def pause() -> None:
        # The attach creates the seeded org, so this runs part way through it.
        taking_up.set()
        may_finish.wait(_WITHIN_SECONDS)

    with _engine(tmp_path, seed_orgs=("acme",)) as (client, headers):
        state = cast("FastAPI", client.app).state
        state.org_registry.on_change(pause)
        remote = _bring_the_forge_up(tmp_path)
        assert taking_up.wait(_WITHIN_SECONDS)

        with ThreadPoolExecutor(max_workers=1) as pool:
            write = pool.submit(client.post, "/api/v1/sources", headers=headers, json=_SOURCE)
            try:
                queued = _eventually(lambda: state.write_turn.statistics().tasks_waiting > 0)
                answered_early = write.done()
            finally:
                may_finish.set()
            written = write.result()
        pushed = _eventually(lambda: _on_master(remote, _STORED_AT))

    assert queued
    assert not answered_early
    assert written.status_code == 201, written.text
    assert pushed


@pytest.mark.parametrize("name", ["organisation", "auth"])
def test_a_step_that_fails_at_attach_keeps_503_until_it_can_run(tmp_path: Path, name: str):
    bad = f"governance/settings/{name}.yaml"
    with _engine(tmp_path) as (client, headers):
        remote = _bring_the_forge_up(tmp_path, {bad: "name: [unclosed\n"})
        cloned = _eventually((tmp_path / "deploy" / bad).exists)
        # Long enough for several more tries of the steps.
        time.sleep(_RETRY_SECONDS * 10)
        held = client.get("/api/v1/sources", headers=headers)

        _push_file(remote, tmp_path / "work", bad, "{}\n")
        attached = _eventually(
            lambda: client.get("/api/v1/sources", headers=headers).status_code == 200
        )

    assert cloned
    assert held.status_code == 503, held.text
    assert attached
