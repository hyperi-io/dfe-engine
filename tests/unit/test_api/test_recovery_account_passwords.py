#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_recovery_account_passwords.py
#  Purpose:      The admin and break-glass passwords, and the recovery sessions they open
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The console's password action on the two recovery accounts, end to end over the API.

The recovery session break-glass or a recovery token opens is tested here too: it
reaches the admin it exists to make and its own sign-out, and nothing else.

Each shape is a booted app over a real local deploy repo and the file secrets
backend: gitops off, a direct-commit deployment, and a review deployment with and
without a forge to open the pull request. A change only counts when it is still
the password after a restart, so most tests boot the engine a second time.

Every password is generated at import: a literal here would be a credential to
whoever copies the fixture next.
"""

import asyncio
import contextlib
import errno
import os
import re
import secrets
import subprocess
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Literal

import jwt
import pytest
from dulwich import porcelain
from dulwich.objects import Blob, Commit, Tree
from dulwich.refs import Ref
from dulwich.repo import Repo
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from scalo.logger import logger

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries, requires_session
from dfe_engine.api.v1 import recovery
from dfe_engine.auth import (
    account_durability,
    admin_retirement,
    auth_settings,
    breakglass,
    recovery_tokens,
)
from dfe_engine.auth.accounts import AccountStore, hash_password, matches_digest
from dfe_engine.auth.auth_settings import AuthSettingsError
from dfe_engine.auth.reauth import REAUTH_HEADER
from dfe_engine.gitcrud import engine
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.forge import ForgeError, PullRequest
from dfe_engine.gitops.repo import (
    GitopsRefusedError,
    GitopsRemoteError,
    GitopsRepo,
    GitopsUnavailableError,
)
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    ClickHouseSettings,
    DeploymentSettings,
    DFESettings,
    GitopsSettings,
    HuntsSettings,
    LocalAuthSettings,
    LoginThrottleSettings,
    SchemasSettings,
    SecretsSettings,
    SeedAccount,
    ServicesSettings,
    SourceSettings,
)
from tests.support.accounts import session_token
from tests.support.breakglass_switch import set_enabled as switch_breakglass
from tests.support.deploy_remote import seeded_remote
from tests.support.merge_commits import make_head_a_merge
from tests.support.orgs import name_your_org
from tests.support.present import present
from tests.support.reauth import waive_reauth
from tests.support.threads import join_or_fail, queued_for_turn, wait_until
from tests.support.throttle_clock import freeze_throttle_clock

MINTED_ADMIN = secrets.token_urlsafe(16)
MINTED_BREAKGLASS = secrets.token_urlsafe(16)
MINTED_USER = secrets.token_urlsafe(16)

DEV = "dev"
PROD = "production"
_ACCOUNTS = "/api/v1/auth/accounts"
_PR_URL = "https://forge.example/deploy/pulls/9"

# Words a person reading the console would not use for what happened.
_JARGON = ("seam", "store operation", "store-backed", "posture", "gitcrud")


def _settings(
    tmp_path: Path,
    *,
    gitops: bool,
    env: str = DEV,
    mode: Literal["solo", "team"] = "team",
    auth_sub: str = "auth",
    secret_path: str = "",
    deploy_kind: Literal["kubernetes", "docker", "unknown"] = "kubernetes",
    rotation_command: str = "",
) -> DFESettings:
    """One deployment shape. ``auth_sub`` names the live account store's directory."""
    for sub in ("sources", "services", "rules", "hunts", auth_sub, "schemas", "secrets"):
        (tmp_path / sub).mkdir(exist_ok=True)
    settings = DFESettings(
        env=env,
        config_dir=str(tmp_path),
        clickhouse=ClickHouseSettings(bootstrap_tables=False),
        deployment=DeploymentSettings(
            target=deploy_kind, namespace="dfe", rotation_command=rotation_command
        ),
        source=SourceSettings(sources_dir=str(tmp_path / "sources")),
        services=ServicesSettings(config_yaml_dir=str(tmp_path / "services")),
        schemas=SchemasSettings(schemas_dir=str(tmp_path / "schemas")),
        hunts=HuntsSettings(rules_dir=str(tmp_path / "rules"), hunt_dir=str(tmp_path / "hunts")),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(tmp_path / auth_sub),
            local=LocalAuthSettings(
                enabled=True,
                admin_password=MINTED_ADMIN,
                breakglass_password=MINTED_BREAKGLASS,
                admin_password_secret_path=secret_path,
            ),
        ),
        secrets=SecretsSettings(provider="file", path=str(tmp_path / "secrets")),
        api=APISettings(jwt_secret="test-secret-key-for-unit-tests-hmac32"),
    )
    if gitops:
        settings.gitops = GitopsSettings(
            enabled=True, local_path=str(tmp_path / "deploy"), push=False, mode=mode
        )
    return settings


@contextlib.contextmanager
def _booted(settings: DFESettings, *, waived: bool = True) -> Generator[tuple[FastAPI, TestClient]]:
    """A started engine, with re-auth grants waived unless *waived* is False.

    Leaving the block stops it, as a pod being replaced does.
    """
    app = create_app(settings=settings)
    if waived:
        waive_reauth(app)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield app, client
    finally:
        _registries.clear()


def _headers(app, settings: DFESettings, username: str) -> dict[str, str]:
    """Headers for *username*. Roles resolve live from group membership."""
    token = session_token(app, settings, {"sub": username, "org_id": "acme", "roles": []})
    return {"Authorization": f"Bearer {token}"}


def _alice(app: FastAPI, settings: DFESettings) -> dict[str, str]:
    """An admin of the deployment's own, who changes the recovery accounts' passwords."""
    store = app.state.account_store
    if store.get("alice") is None:
        store.create("alice", MINTED_USER, groups=["dfe-admins"])
        app.state.group_store.add_member("dfe-admins", "alice")
    return _headers(app, settings, "alice")


def _reset(client: TestClient, headers: dict[str, str], username: str, new: str) -> dict:
    resp = client.post(
        f"{_ACCOUNTS}/{username}/reset-password", json={"new_password": new}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _logs_in(client: TestClient, username: str, password: str) -> bool:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    return resp.status_code == 200


def _assert_plain(message: str) -> None:
    lowered = message.lower()
    for word in _JARGON:
        assert word not in lowered, f"{word!r} in {message!r}"


class _RecordingForge:
    """Opens a pull request and records it. The forge's HTTP call is not under test."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        self.opened.append(head)
        return PullRequest(number=9, url=_PR_URL, branch=head)


# -- breakglass: the switch answers only the right password ---


def _login(client: TestClient, username: str, password: str):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


class TestBreakglassSwitchAtLogin:
    """A wrong password learns nothing of the switch, and counts as a failed sign-in."""

    @pytest.mark.parametrize(
        ("enabled", "right", "status", "counted"),
        [
            pytest.param(True, True, 200, False, id="enabled-right-password"),
            pytest.param(True, False, 401, True, id="enabled-wrong-password"),
            pytest.param(False, False, 401, True, id="disabled-wrong-password"),
            pytest.param(False, True, 403, False, id="disabled-right-password"),
        ],
    )
    def test_the_switch_is_told_only_to_the_right_password(
        self, tmp_path, monkeypatch, enabled: bool, right: bool, status: int, counted: bool
    ):
        freeze_throttle_clock(monkeypatch)
        settings = _settings(tmp_path, gitops=True)
        # One failure is enough to make the next sign-in for the name wait.
        settings.auth.login_throttle = LoginThrottleSettings(username_failures=1)
        password = MINTED_BREAKGLASS if right else secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            switch_breakglass(app.state.gitcrud, enabled, "tester")
            generic = _login(client, "nobody", secrets.token_urlsafe(16))
            resp = _login(client, breakglass.USERNAME, password)
            # Waits (429) only when the attempt before it was counted as failed.
            following = _login(client, breakglass.USERNAME, MINTED_BREAKGLASS)

        assert resp.status_code == status, resp.text
        if status == 401:
            assert resp.json() == generic.json()
        if status == 403:
            assert resp.json()["code"] == "breakglass_disabled"
            assert "turned off" in resp.json()["detail"]
        assert (following.status_code == 429) is counted, following.text


# -- breakglass: its hash lives in the deploy repo ------------


class TestBreakglassOnADirectCommitDeployment:
    """Dev, solo or auto-merge: the new hash lands on the deploy repo's main at once."""

    def test_the_new_password_is_committed_and_reported_durable(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            body = _reset(client, _alice(app, settings), "breakglass", new)

            git = body["git"]
            assert (git["enabled"], git["committed"], git["merged"]) == (True, True, True)
            assert git["pending"] is None
            assert matches_digest(new, breakglass.stored_hash(app.state.gitcrud))
            assert _logs_in(client, "breakglass", new)

    def test_a_rebuilt_engine_keeps_the_new_password(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            _reset(client, _alice(app, settings), "breakglass", new)

        rebuilt = _settings(tmp_path, gitops=True, auth_sub="rebuilt-auth")
        with _booted(rebuilt) as (app, client):
            assert _logs_in(client, "breakglass", new)
            assert not _logs_in(client, "breakglass", MINTED_BREAKGLASS)

    def test_a_restart_on_the_same_store_keeps_the_new_password(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            _reset(client, _alice(app, settings), "breakglass", new)

        with _booted(settings) as (app, client):
            assert app.state.account_store.verify_password("breakglass", new)

    def test_git_status_reports_it_merged(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            _reset(client, headers, "breakglass", secrets.token_urlsafe(16))

            resp = client.get(f"{_ACCOUNTS}/breakglass/git-status", headers=headers)

            assert resp.status_code == 200, resp.text
            assert (resp.json()["enabled"], resp.json()["merged"]) == (True, True)

    def test_breakglass_cannot_change_its_own_password(self, tmp_path):
        """A leaked break-glass password must not let its holder lock the operator out (#347)."""
        settings = _settings(tmp_path, gitops=True)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_ACCOUNTS}/reset-password",
                json={"current_password": MINTED_BREAKGLASS, "new_password": new},
                headers=_headers(app, settings, "breakglass"),
            )
            assert (resp.status_code, resp.json()["code"]) == (403, "recovery_session")

        rebuilt = _settings(tmp_path, gitops=True, auth_sub="rebuilt-auth")
        with _booted(rebuilt) as (app, client):
            assert _logs_in(client, "breakglass", MINTED_BREAKGLASS)
            assert not _logs_in(client, "breakglass", new)


class TestBreakglassOnAReviewDeployment:
    """Production with DFE_ENGINE_GITOPS_MODE=team: main changes only when the review merges."""

    def test_with_a_forge_the_change_waits_on_the_pull_request(self, tmp_path):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            forge = _RecordingForge()
            app.state.forge = forge

            git = _reset(client, _alice(app, settings), "breakglass", new)["git"]

            assert (git["enabled"], git["committed"], git["merged"]) == (True, True, False)
            assert git["pending"]["pr_url"] == _PR_URL
            assert len(forge.opened) == 1
            # main still carries the old hash until someone merges the review.
            assert matches_digest(MINTED_BREAKGLASS, breakglass.stored_hash(app.state.gitcrud))
            assert _logs_in(client, "breakglass", new)

    def test_without_a_forge_it_hands_back_the_merge_command(self, tmp_path):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            app.state.forge = None
            headers = _alice(app, settings)

            git = _reset(client, headers, "breakglass", secrets.token_urlsafe(16))["git"]

            assert (git["committed"], git["merged"]) == (True, False)
            assert git["pending"]["pr_url"] is None
            assert git["pending"]["branch"]
            assert "git merge" in git["pending"]["command"]
            assert git["pending"]["branch"] in git["pending"]["command"]
            status = client.get(f"{_ACCOUNTS}/breakglass/git-status", headers=headers).json()
            assert (status["enabled"], status["merged"]) == (True, False)


# What happens after the first boot, and the password that works once the engine restarts.
_BAD_DATE = "a: 2020-99-99\n"
_FIRST, _SECOND, _HAND = (secrets.token_urlsafe(16) for _ in range(3))
_RESTARTS = {
    "not-merged": (["change"], _FIRST),
    "not-merged-and-started-twice": (["change", "restart"], _FIRST),
    "signed-out-everywhere": (["change", "sign-out"], _FIRST),
    "changed-twice": (["change", "change"], _SECOND),
    "merged": (["change", "merge-1"], _FIRST),
    "merged-and-signed-out-everywhere": (["change", "merge-1", "sign-out"], _FIRST),
    "changed-again-after-the-merge": (["change", "merge-1", "change"], _SECOND),
    "the-first-of-two-merged": (["change", "change", "merge-1"], _SECOND),
    "closed": (["change", "close"], None),
    "closed-after-a-restart": (["change", "restart", "close"], None),
    "the-first-of-two-merged-and-the-second-closed": (
        ["change", "change", "merge-1", "close"],
        _FIRST,
    ),
    "rolled-back": (["change", "merge-1", "merge-0"], None),
    "rolled-back-after-a-restart": (["change", "merge-1", "restart", "merge-0"], None),
    "rolled-back-while-a-second-waits": (["change", "merge-1", "change", "merge-0"], None),
    "the-first-of-two-rolled-back": (["change", "change", "merge-1", "merge-0"], None),
    "changed-after-a-roll-back": (
        ["change", "merge-1", "merge-0", "restart", "change"],
        _SECOND,
    ),
    "hand-edit-while-it-waits": (["change", "hand-edit"], _FIRST),
    "hand-edit-once-closed": (["change", "hand-edit", "close"], _HAND),
    "hand-edit-once-merged": (["change", "merge-1", "hand-edit"], _HAND),
    "beside-a-review-that-does-not-load": (["change", "break-a-review"], _FIRST),
    "closed-beside-one-that-does-not-load": (["change", "close", "break-a-review"], None),
    "main-does-not-load": (["change", "break-main"], _FIRST),
    "main-corrected": (["change", "break-main", "correct-main"], _FIRST),
    "main-corrected-and-closed": (["change", "break-main", "correct-main", "close"], None),
}


class TestAReviewDeploymentRestarts:
    """A changed password holds while its review is open, and main's does from then on."""

    @staticmethod
    def _repo_copy(app: FastAPI, username: str) -> dict:
        """What a review of *username*'s live password carries."""
        account = app.state.account_store.get(username)
        if username == breakglass.USERNAME:
            return {"password_hash": account.password_hash}
        return account.model_dump(exclude={"username"})

    @staticmethod
    def _to_main(app: FastAPI, username: str, doc: dict) -> None:
        gc = app.state.gitcrud
        if username == breakglass.USERNAME:
            key, digest = breakglass.KEY_HASH, doc["password_hash"]
            gc.set_key(breakglass.CLASS, breakglass.NAME, key, digest, "operator")
        else:
            gc.put(account_durability.ACCOUNTS_CLASS, username, doc, "operator", "rbac: merge")

    @staticmethod
    def _file(username: str) -> str:
        """The deploy repo file *username*'s password is in."""
        if username == breakglass.USERNAME:
            return "governance/settings/auth.yaml"
        return f"governance/rbac/accounts/{username}.yaml"

    @staticmethod
    def _close(app: FastAPI) -> None:
        """Delete every review branch, merged or not."""
        with Repo(str(app.state.gitcrud.repo_path)) as repo:
            for ref in repo.get_refs():
                if ref.startswith(b"refs/heads/dfe/"):
                    del repo.refs[ref]

    @pytest.mark.parametrize("username", ["admin", "breakglass"])
    @pytest.mark.parametrize("case", _RESTARTS)
    def test_the_password_after_a_restart(self, tmp_path, username, case):
        steps, expected = _RESTARTS[case]
        settings = _settings(tmp_path, gitops=True, env=PROD)
        shipped = MINTED_ADMIN if username == "admin" else MINTED_BREAKGLASS
        waiting = [_FIRST, _SECOND]
        copies: list[dict] = []
        for boot in " ".join(steps).split("restart"):
            with _booted(settings) as (app, client):
                app.state.forge = _RecordingForge()
                headers = _alice(app, settings)
                copies = copies or [self._repo_copy(app, username)]
                for step in boot.split():
                    if step == "change":
                        git = _reset(client, headers, username, waiting.pop(0))["git"]
                        assert git["merged"] is False
                        copies.append(self._repo_copy(app, username))
                    elif step == "sign-out":
                        ended = app.state.account_store.end_sessions(username)
                        account_durability.publish_session_end(
                            app.state.gitcrud, ended, actor=username
                        )
                    elif step == "hand-edit":
                        edited = {"password_hash": hash_password(_HAND, rounds=4)}
                        self._to_main(app, username, {**copies[-1], **edited})
                    elif step == "close":
                        self._close(app)
                    elif step.startswith("break-"):
                        branch = "dfe/another" if step == "break-a-review" else None
                        repo, file = app.state.gitcrud.repo, self._file(username)
                        good = (repo.path / file).read_text(encoding="utf-8")
                        repo.publish({file: _BAD_DATE}, "edit", branch=branch)
                    elif step == "correct-main":
                        repo.publish({file: good}, "edit")
                    else:
                        self._to_main(app, username, copies[int(step.removeprefix("merge-"))])

        with _booted(settings) as (app, client):
            works = [
                password
                for password in (shipped, _FIRST, _SECOND, _HAND)
                if app.state.account_store.verify_password(username, password)
            ]
            assert works == [expected or shipped]
            assert _logs_in(client, username, works[0])

    @pytest.mark.parametrize("username", ["admin", "breakglass"])
    def test_another_engine_starting_keeps_it_and_an_empty_store_takes_the_repos(
        self, tmp_path, username
    ):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            app.state.forge = _RecordingForge()
            _reset(client, _alice(app, settings), username, _FIRST)
            with _booted(settings) as (_, other):
                assert _logs_in(other, username, _FIRST)
            assert _logs_in(client, username, _FIRST)

        rebuilt = _settings(tmp_path, gitops=True, env=PROD, auth_sub="rebuilt-auth")
        with _booted(rebuilt) as (_, client):
            assert not _logs_in(client, username, _FIRST)
            assert _logs_in(
                client, username, MINTED_ADMIN if username == "admin" else MINTED_BREAKGLASS
            )

    @pytest.mark.parametrize("username", ["admin", "breakglass"])
    def test_an_empty_store_beside_a_main_that_does_not_load(self, tmp_path, username):
        with _booted(_settings(tmp_path, gitops=True, env=PROD)) as (app, _):
            app.state.gitcrud.repo.publish({self._file(username): _BAD_DATE}, "edit")

        rebuilt = _settings(tmp_path, gitops=True, env=PROD, auth_sub="rebuilt-auth")
        with _booted(rebuilt) as (app, client):
            path = app.state.gitcrud.repo_path / self._file(username)
            assert path.read_text(encoding="utf-8") == _BAD_DATE
            assert _logs_in(client, "admin", MINTED_ADMIN)
            assert _logs_in(client, "breakglass", MINTED_BREAKGLASS)

    @pytest.mark.parametrize("auth_sub", ["auth", "rebuilt-auth"])
    @pytest.mark.parametrize("merged", [False, True], ids=["edited", "merged"])
    def test_the_switch_and_the_retirement_hold_beside_settings_that_do_not_load(
        self, tmp_path, auth_sub, merged
    ):
        with _booted(_settings(tmp_path, gitops=True, env=PROD)) as (app, _):
            admin_retirement.set_retired(app.state.gitcrud, "operator")
            switch_breakglass(app.state.gitcrud, False, "operator")
            repo, file = app.state.gitcrud.repo, self._file("breakglass")
            parents = [present(app.state.gitcrud.head_revision())]
            if merged:
                digest = hash_password(_FIRST, rounds=4)
                repo.publish({file: f"breakglass: {{password_hash: {digest}}}\n"}, "edit")
                parents.append(present(app.state.gitcrud.head_revision()))
            repo.publish({file: _BAD_DATE}, "edit")
            make_head_a_merge(repo.path, parents)

        with _booted(_settings(tmp_path, gitops=True, env=PROD, auth_sub=auth_sub)) as (_, client):
            assert not _logs_in(client, "admin", MINTED_ADMIN)
            assert not _logs_in(client, "breakglass", MINTED_BREAKGLASS)
            assert not _logs_in(client, "breakglass", _FIRST)

    @pytest.mark.parametrize("content", [_BAD_DATE, "breakglass: off\n"])
    def test_no_hash_is_minted_into_settings_that_cannot_take_one(self, tmp_path, content):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        repo = GitopsRepo(local_path=settings.gitops.local_path, push=False)
        repo.ensure()
        file = self._file("breakglass")
        for version in ("admin_retired: false\n", content):
            repo.publish({file: version}, "edit")

        with _booted(settings) as (_, client):
            assert _logs_in(client, "admin", MINTED_ADMIN)
            assert not _logs_in(client, "breakglass", MINTED_BREAKGLASS)

        assert (repo.path / file).read_text(encoding="utf-8") == content

    @pytest.mark.parametrize(
        ("content", "fault"),
        [
            (_BAD_DATE, "the value of a is not valid"),
            ("a: 1\nb: [x\n", "line 3 is not valid"),
            ("- a\n", "it is not a YAML mapping"),
            ("breakglass: off\n", "the value of breakglass is not a mapping"),
            ('note: "a\\x85b"\n', "the entry 'note' can't be written back"),
            ('ok: 1\n"a\\x85b": 1\n', "the entry 'a\\x85b' can't be written back"),
        ],
    )
    def test_a_reset_is_refused_whole_beside_settings_that_cannot_take_it(
        self, tmp_path, content, fault
    ):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        file = self._file("breakglass")
        with _booted(settings) as (app, client):
            app.state.gitcrud.repo.publish({file: content}, "edit")
            before = app.state.account_store.get("breakglass")

            resp = client.post(
                f"{_ACCOUNTS}/breakglass/reset-password",
                json={"new_password": _FIRST},
                headers=_alice(app, settings),
            )

            assert resp.status_code == 503, resp.text
            assert resp.json()["detail"] == f"{file} in the deploy repo can't be changed: {fault}"
            assert app.state.account_store.get("breakglass") == before
            assert (app.state.gitcrud.repo_path / file).read_text(encoding="utf-8") == content

    def test_settings_that_link_out_of_the_repo_are_refused_unread(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        outside = tmp_path / "outside.yaml"
        outside.write_text("a: 1\nkey: [x\n", encoding="utf-8")
        with _booted(settings) as (app, _):
            crud = app.state.gitcrud
            file = crud.repo_path / self._file("breakglass")
            file.unlink(missing_ok=True)
            file.symlink_to(outside)
            with pytest.raises(AuthSettingsError, match="it is a link out of the deploy repo"):
                auth_settings.check_writable(crud)

    @pytest.mark.parametrize(
        ("error", "why"),
        [
            (PermissionError(errno.EACCES, "Permission denied"), "Permission denied"),
            (TimeoutError("held by another writer"), "TimeoutError"),
            (GitopsRemoteError("https://forge.example"), "the deploy repo's remote did not answer"),
        ],
        ids=["os", "lock", "remote"],
    )
    def test_a_reset_says_why_settings_that_load_were_not_read(
        self, tmp_path, monkeypatch, error, why
    ):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            before = app.state.account_store.get("breakglass")
            headers = _alice(app, settings)
            read = engine.yaml_load_scoped

            def fail(file):
                if file.name == "auth.yaml":
                    raise error
                return read(file)

            monkeypatch.setattr(engine, "yaml_load_scoped", fail)
            resp = client.post(
                f"{_ACCOUNTS}/breakglass/reset-password",
                json={"new_password": _FIRST},
                headers=headers,
            )

            assert resp.status_code == 503, resp.text
            assert resp.json()["detail"] == (
                f"{self._file('breakglass')} in the deploy repo can't be read right now: {why}"
            )
            assert app.state.account_store.get("breakglass") == before

    def test_a_refused_sign_in_names_the_settings_file_that_does_not_load(self, tmp_path):
        with _booted(_settings(tmp_path, gitops=True, env=PROD)) as (app, client):
            switch_breakglass(app.state.gitcrud, False, "operator")
            app.state.gitcrud.repo.publish({self._file("breakglass"): _BAD_DATE}, "edit")

            resp = _login(client, breakglass.USERNAME, MINTED_BREAKGLASS)

        assert (resp.status_code, resp.json()["code"]) == (403, "breakglass_disabled")
        assert resp.json()["detail"] == (
            "The break-glass account is turned off, because "
            f"{self._file('breakglass')} in the deploy repo could not be read."
        )

    @pytest.mark.parametrize("kept", [False, True], ids=["empty-store", "admin-in-store"])
    def test_the_admin_is_held_while_no_version_of_the_settings_loads(self, tmp_path, kept):
        if kept:
            with _booted(_settings(tmp_path, gitops=False, env=PROD)):
                pass
        settings = _settings(tmp_path, gitops=True, env=PROD)
        file = self._file("breakglass")
        repo = GitopsRepo(local_path=settings.gitops.local_path, push=False)
        repo.ensure()
        for number in range(2):
            repo.publish({file: f"{_BAD_DATE}b: {number}\n"}, "edit")
        durable = AccountStore(tmp_path / "durable")
        durable.create("admin", MINTED_ADMIN, groups=["dfe-admins"], allow_protected=True)
        durable.create("carol", MINTED_USER, groups=["dfe-viewers"])
        folder = GitCrud(repo).resource_class("accounts").directory
        copies = {
            f"{folder}/{name}.yaml": (tmp_path / "durable" / f"{name}.yaml").read_text("utf-8")
            for name in ("admin", "carol")
        }
        repo.publish(copies, "accounts")

        with _booted(settings) as (app, client):
            stored = app.state.account_store.get("admin")
            held = _login(client, "admin", MINTED_ADMIN)
            restored = _logs_in(client, "carol", MINTED_USER)
            _alice(app, settings)
            others = _logs_in(client, "alice", MINTED_USER)
            app.state.gitcrud.repo.publish({file: "{}\n"}, "edit")
            repaired = _logs_in(client, "admin", MINTED_ADMIN)
        with _booted(settings) as (_, client):
            restarted = _logs_in(client, "admin", MINTED_ADMIN)

        assert (stored is not None) is kept
        assert held.status_code == 503, held.text
        assert int(held.headers["Retry-After"]) > 0
        assert (restored, others, repaired, restarted) == (True, True, kept, True)

    @pytest.mark.parametrize("gitops", [False, True], ids=["store", "gitops"])
    @pytest.mark.parametrize(
        ("file", "content"),
        [
            ("auth/accounts/admin.yaml", "enabled: [no\n"),
            ("auth/accounts/breakglass.yaml", "enabled: [no\n"),
            ("auth/accounts/shared.yaml", "password_hash: {}\n"),
            ("auth/groups/dfe-admins.yaml", ""),
            ("auth/groups/dfe-admins.yaml", "last_sync_at: 2026-13-45\n"),
            ("auth/groups/dfe-viewers.yaml", _BAD_DATE),
            ("rbac/roles.yaml", "roles: [\n"),
            ("rbac/roles.yaml", ""),
        ],
    )
    def test_a_start_leaves_a_damaged_file_as_it_is(self, tmp_path, gitops, file, content):
        settings = _settings(tmp_path, gitops=gitops, env=PROD)
        settings.auth.local.seed_accounts = [
            SeedAccount(username=name, password=MINTED_USER, groups=["dfe-viewers"])
            for name in ("shared", "other")
        ]
        with _booted(settings):
            pass
        damaged = tmp_path / file
        damaged.write_text(content, encoding="utf-8")

        with _booted(settings) as (app, client):
            others = _logs_in(client, "other", MINTED_USER)
            admin = _logs_in(client, "admin", MINTED_ADMIN)
            groups = app.state.account_store.snapshot()

        assert others
        assert admin is (damaged.stem != "admin")
        assert damaged.read_text(encoding="utf-8") == content
        held = {account.username: account.groups for account in groups}
        assert held["other"] == ["dfe-viewers"]
        assert held.get("admin") == (None if damaged.stem == "admin" else ["dfe-admins"])

    def test_a_first_start_passes_over_default_groups_that_do_not_load(self, tmp_path):
        settings = _settings(tmp_path, gitops=False, env=PROD)
        groups = tmp_path / "auth" / "groups"
        groups.mkdir()
        (groups / "dfe-admins.yaml").write_text("", encoding="utf-8")
        (groups / "dfe-viewers.yaml").write_text(_BAD_DATE, encoding="utf-8")

        with _booted(settings) as (app, client):
            names = [group.name for group in app.state.group_store.list()]
            assert _logs_in(client, "admin", MINTED_ADMIN)

        assert names == ["dfe-admins", "dfe-analysts", "dfe-infra", "dfe-ingest"]

    @pytest.mark.parametrize("username", ["admin", "breakglass"])
    def test_turning_gitops_on_over_a_store_in_use(self, tmp_path, username):
        with _booted(_settings(tmp_path, gitops=False, env=PROD)):
            pass
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            app.state.forge = _RecordingForge()
            headers = _alice(app, settings)
            _reset(client, headers, username, _FIRST)
            first = self._repo_copy(app, username)
            _reset(client, headers, username, _SECOND)
            self._to_main(app, username, first)
        with _booted(settings) as (app, client):
            assert _logs_in(client, username, _SECOND)
            self._close(app)
        with _booted(settings) as (_, client):
            assert _logs_in(client, username, _FIRST)
            assert not _logs_in(client, username, _SECOND)

    @pytest.mark.parametrize("username", ["admin", "breakglass"])
    @pytest.mark.parametrize(
        ("steps", "settled"),
        [([], _FIRST), (["close"], None), (["close", "change"], _SECOND)],
        ids=["open", "closed", "closed-and-changed-again"],
    )
    def test_a_start_that_cannot_read_the_reviews(
        self, tmp_path, monkeypatch, audit_events, username, steps, settled
    ):
        """The live password holds, and settles without a restart once they can be read."""
        settings = _settings(tmp_path, gitops=True, env=PROD)
        settings.gitops.converge_interval_seconds = 0.1
        with _booted(settings) as (app, client):
            app.state.forge = _RecordingForge()
            _reset(client, _alice(app, settings), username, _FIRST)

        def unreadable(*args, **kwargs):
            raise GitopsRemoteError("no route to the forge")

        begun: list[None] = []
        ended: list[int] = []
        settle = account_durability.settle_kept_passwords

        def counted_pass(*args):
            begun.append(None)
            number = len(begun)
            settle(*args)
            ended.append(number)

        monkeypatch.setattr(account_durability, "settle_kept_passwords", counted_pass)

        with monkeypatch.context() as away:
            away.setattr(GitopsRepo, "review_branch_files", unreadable)
            with _booted(settings) as (app, client):
                app.state.forge = _RecordingForge()
                store = app.state.account_store
                assert _logs_in(client, username, _FIRST)
                if "close" in steps:
                    self._close(app)
                if "change" in steps:
                    _reset(client, _alice(app, settings), username, _SECOND)
                after = len(begun)
                wait_until(lambda: ended and ended[-1] > after)
                (warned,) = [e for e in audit_events if e.get("error") == "no route to the forge"]
                assert (warned["account"], list(store.unsettled)) == (username, [username])

                away.undo()
                wait_until(lambda: not store.unsettled)

                shipped = MINTED_ADMIN if username == "admin" else MINTED_BREAKGLASS
                works = [
                    p for p in (shipped, _FIRST, _SECOND) if store.verify_password(username, p)
                ]
                assert (store.unsettled, works) == ({}, [settled or shipped])


# -- admin: its first password comes from the deployment ------


class TestAdminReset:
    @pytest.mark.parametrize("gitops", [True, False], ids=["gitops", "no-gitops"])
    def test_a_reset_survives_a_restart(self, tmp_path, gitops):
        settings = _settings(tmp_path, gitops=gitops)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            body = _reset(client, _alice(app, settings), "admin", new)
            assert body["git"]["enabled"] is gitops
            assert body["git"]["merged"] is True

        with _booted(settings) as (app, client):
            assert _logs_in(client, "admin", new)
            assert not _logs_in(client, "admin", MINTED_ADMIN)

    def test_a_rebuilt_engine_restores_the_reset_from_the_deploy_repo(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            _reset(client, _alice(app, settings), "admin", new)

        rebuilt = _settings(tmp_path, gitops=True, auth_sub="rebuilt-auth")
        with _booted(rebuilt) as (app, client):
            assert _logs_in(client, "admin", new)


class TestRotate:
    """Rotate writes the value the deployment injects. Only the admin has one."""

    def test_breakglass_is_pointed_at_reset_in_plain_words(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_ACCOUNTS}/breakglass/rotate-password",
                json={"new_password": secrets.token_urlsafe(16)},
                headers=_alice(app, settings),
            )

        assert resp.status_code == 400
        assert resp.json()["code"] == "not_store_backed"
        message = resp.json()["detail"]
        _assert_plain(message)
        assert "breakglass" in message
        assert "reset" in message.lower()

    @pytest.mark.parametrize(
        ("kind", "rotation_command", "command"),
        [
            ("kubernetes", "", "kubectl -n dfe patch secret dfe-engine"),
            # A checkout keeps the password in env/engine.env and re-reads it on `make up`.
            ("docker", "", "env/engine.env, then: make up"),
            # A published compose install has no checkout, so the deployer names its own way.
            (
                "docker",
                "DFE_ADMIN_PASSWORD=<new-password> docker compose -f oci://example/dfe up -d",
                "DFE_ADMIN_PASSWORD=<new-password> docker compose -f oci://example/dfe up -d",
            ),
        ],
    )
    def test_without_a_secret_path_it_names_where_to_change_it(
        self, tmp_path, kind, rotation_command, command
    ):
        settings = _settings(
            tmp_path, gitops=False, deploy_kind=kind, rotation_command=rotation_command
        )
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_ACCOUNTS}/admin/rotate-password",
                json={"new_password": secrets.token_urlsafe(16)},
                headers=_alice(app, settings),
            )

        assert resp.status_code == 501
        body = resp.json()
        assert body["code"] == "admin_password_kept_outside_dfe"
        _assert_plain(body["detail"])
        assert command in body["detail"]
        assert command in body["store_command"]

    def test_with_a_secret_path_it_writes_the_secret_store(self, tmp_path):
        settings = _settings(tmp_path, gitops=False, secret_path="auth/admin-password")
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_ACCOUNTS}/admin/rotate-password",
                json={"new_password": new},
                headers=_alice(app, settings),
            )

        assert resp.status_code == 200, resp.text
        _assert_plain(resp.json()["message"])
        assert build_secrets(settings.secrets).get("auth/admin-password") == new


# -- The admin is kept, on every shape ------------------------


def _complete_setup(app: FastAPI, settings: DFESettings) -> dict[str, str]:
    """Your organisation and an admin of the deployment's own: setup is complete."""
    name_your_org(app=app)
    return _alice(app, settings)


class TestTheAdminIsKept:
    @pytest.mark.parametrize("gitops", [True, False], ids=["gitops", "no-gitops"])
    def test_completing_setup_keeps_the_admin_enabled_and_listed(self, tmp_path, gitops):
        settings = _settings(tmp_path, gitops=gitops)
        with _booted(settings) as (app, client):
            headers = _complete_setup(app, settings)

            status = client.get("/api/v1/auth/setup-status").json()
            listed = client.get(f"{_ACCOUNTS}?include_core=true", headers=headers).json()

            assert status["initial_setup"]["complete"] is True
            assert status["admin_retired"] is False
            names = {row["username"]: row for row in listed["items"]}
            assert names["admin"]["enabled"] is True
            assert ("breakglass" in names) is gitops

    @pytest.mark.parametrize("gitops", [True, False], ids=["gitops", "no-gitops"])
    def test_after_setup_the_admin_password_can_be_reset(self, tmp_path, gitops):
        settings = _settings(tmp_path, gitops=gitops)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            headers = _complete_setup(app, settings)

            _reset(client, headers, "admin", new)

            assert _logs_in(client, "admin", new)


class TestTheE2eResetKeepsBothRecoveryAccounts:
    def test_reset_all_puts_breakglass_back_on_its_configured_password(self, tmp_path):
        settings = _settings(tmp_path, gitops=True, env="test")
        settings.e2e_server = True
        changed = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            _reset(client, _alice(app, settings), "breakglass", changed)

            resp = client.post("/api/e2e/seed-static", json={"script": "reset_all"})
            assert resp.status_code == 200, resp.text

            assert _logs_in(client, "breakglass", MINTED_BREAKGLASS)
            assert not _logs_in(client, "breakglass", changed)
            assert "breakglass" in app.state.group_store.get("dfe-admins").members
            assert matches_digest(MINTED_BREAKGLASS, breakglass.stored_hash(app.state.gitcrud))


# -- Recovery sessions: break-glass and recovery tokens -------

_RECOVERY = "/api/v1/auth/recovery"
# The only routes a recovery session reaches: the admin it exists to make, and signing out.
_RECOVERY_ROUTES = frozenset({("POST", f"{_RECOVERY}/admin"), ("POST", "/api/v1/auth/logout")})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _breakglass_session(client: TestClient) -> dict[str, str]:
    resp = _login(client, breakglass.USERNAME, MINTED_BREAKGLASS)
    assert resp.status_code == 200, resp.text
    return _bearer(resp.json()["access_token"])


def _issue(client: TestClient, headers: dict[str, str], count: int = 3) -> list[str]:
    resp = client.post(f"{_RECOVERY}/tokens", json={"count": count}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["tokens"]


def _redeem(client: TestClient, token: str):
    return client.post(f"{_RECOVERY}/login", json={"token": token})


def _token_session(client: TestClient, token: str) -> dict[str, str]:
    resp = _redeem(client, token)
    assert resp.status_code == 200, resp.text
    return _bearer(resp.json()["access_token"])


def _session_routes(app: FastAPI) -> list[tuple[str, str]]:
    """Every method and path the app serves behind a session, as mounted."""
    served = []
    for route in iter_route_contexts(app.router.routes):
        if not isinstance(route.original_route, APIRoute) or route.path_format is None:
            continue
        if not requires_session(route.dependant):
            continue
        served.extend((method, route.path_format) for method in route.methods or ())
    return sorted(served)


def _filled(path: str) -> str:
    """*path* with each parameter given a value, so the request reaches its route."""
    return re.sub(r"\{[^}]+\}", "x", path)


@contextlib.contextmanager
def _audited() -> Generator[list[dict]]:
    """The audit events logged inside the block, each as its message and fields."""
    lines: list = []
    sink = logger.add(lines.append, level="INFO")
    events: list[dict] = []
    try:
        yield events
    finally:
        logger.remove(sink)
        events.extend(
            {"event": m.record["message"], **m.record["extra"]}
            for m in lines
            if m.record["message"].startswith("auth.")
        )


def _session_of(kind: str, app: FastAPI, client: TestClient, settings: DFESettings):
    """A recovery session of *kind*: the break-glass password, or a recovery token."""
    if kind == "breakglass":
        return _breakglass_session(client)
    return _token_session(client, _issue(client, _alice(app, settings), count=1)[0])


def _make_admin(client: TestClient, headers: dict[str, str], username: str, password: str):
    return client.post(
        f"{_RECOVERY}/admin", json={"username": username, "password": password}, headers=headers
    )


class TestARecoverySessionIsNarrow:
    """Break-glass and a recovery token buy one admin, never the deployment (#347)."""

    def test_a_breakglass_login_is_a_recovery_session_with_no_standing(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (_app, client):
            resp = _login(client, breakglass.USERNAME, MINTED_BREAKGLASS)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["recovery_session"] is True
        assert body["roles"] == []
        claims = jwt.decode(body["access_token"], options={"verify_signature": False})
        assert claims["recovery_session"] is True
        assert (claims["roles"], claims["groups"], claims["org_ids"]) == ([], [], [])

    def test_an_ordinary_login_is_not_a_recovery_session(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            _alice(app, settings)
            resp = _login(client, "alice", MINTED_USER)

        assert resp.status_code == 200, resp.text
        assert resp.json()["recovery_session"] is False

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_every_other_route_refuses_it(self, tmp_path, kind):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            routes = [route for route in _session_routes(app) if route not in _RECOVERY_ROUTES]
            answered = {
                (method, path): client.request(method, _filled(path), headers=headers)
                for method, path in routes
            }

        assert len(routes) > 100
        reached = {
            route: (resp.status_code, resp.json().get("code"))
            for route, resp in answered.items()
            if (resp.status_code, resp.json().get("code")) != (403, "recovery_session")
        }
        assert reached == {}

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_it_cannot_rotate_the_recovery_credentials(self, tmp_path, kind):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            rotate = client.post(f"{_RECOVERY}/tokens", json={"count": 2}, headers=headers)
            own = client.post(
                f"{_ACCOUNTS}/reset-password",
                json={"current_password": MINTED_BREAKGLASS, "new_password": MINTED_USER},
                headers=headers,
            )
            other = client.post(
                f"{_ACCOUNTS}/breakglass/reset-password",
                json={"new_password": MINTED_USER},
                headers=headers,
            )
            still = _logs_in(client, breakglass.USERNAME, MINTED_BREAKGLASS)

        for resp in (rotate, own, other):
            assert (resp.status_code, resp.json()["code"]) == (403, "recovery_session")
        assert still

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_it_creates_a_local_admin_once_and_ends(self, tmp_path, kind):
        settings = _settings(tmp_path, gitops=True)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            with _audited() as events:
                made = _make_admin(client, headers, "ops", password)
            again = _make_admin(client, headers, "ops2", password)
            signed_in = _login(client, "ops", password)
            me = client.get("/api/v1/auth/me", headers=_bearer(signed_in.json()["access_token"]))

        assert made.status_code == 200, made.text
        assert made.json() == {"username": "ops", "action": "created"}
        assert (again.status_code, again.json()["code"]) == (401, "session_ended")
        assert "admin" in me.json()["roles"]
        recovered = [e for e in events if e["event"] == "auth.recovery.admin"]
        assert [(e["username"], e["action"]) for e in recovered] == [("ops", "created")]
        # A token session's end is committed. Break-glass has no file to hold one.
        ended = [e for e in events if e["event"] == "auth.recovery.session_end"]
        assert [e["end_published"] for e in ended] == [kind == "recovery-token"]

    def test_it_resets_a_locked_out_local_admin(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            _alice(app, settings)
            app.state.account_store.update("alice", enabled=False, blocked=True)
            headers = _breakglass_session(client)

            resp = _make_admin(client, headers, "alice", password)

            assert resp.status_code == 200, resp.text
            assert resp.json() == {"username": "alice", "action": "reset"}
            assert _logs_in(client, "alice", password)
            assert not _logs_in(client, "alice", MINTED_USER)

    @pytest.mark.parametrize(
        ("username", "code"),
        [
            pytest.param("breakglass", "protected_account", id="breakglass"),
            pytest.param("admin", "protected_account", id="bootstrap-admin"),
            pytest.param("viewer", "not_a_local_admin", id="not-an-admin"),
        ],
    )
    def test_it_refuses_any_other_account(self, tmp_path, username, code):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            app.state.account_store.create("viewer", MINTED_USER, groups=["dfe-viewers"])
            app.state.group_store.add_member("dfe-viewers", "viewer")
            headers = _breakglass_session(client)

            resp = _make_admin(client, headers, username, secrets.token_urlsafe(16))

            assert (resp.status_code, resp.json()["code"]) == (409, code)
            assert _logs_in(client, breakglass.USERNAME, MINTED_BREAKGLASS)

    def test_an_ordinary_admin_cannot_take_the_recovery_route(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            resp = _make_admin(client, _alice(app, settings), "ops", secrets.token_urlsafe(16))
            created = app.state.account_store.get("ops")

        assert (resp.status_code, resp.json()["code"]) == (403, "recovery_session_required")
        assert created is None

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_signing_out_ends_it(self, tmp_path, kind):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            out = client.post("/api/v1/auth/logout", headers=headers)
            after = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))

        assert out.status_code == 204, out.text
        assert (after.status_code, after.json()["code"]) == (401, "session_ended")


_NO_SUCH_TOKEN = "dfe_rt_00000000_" + "0" * 64


class TestRecoveryTokens:
    """A set issued at the end of setup, each token good for one recovery session (#347)."""

    def test_a_set_is_shown_once_and_only_its_hashes_are_committed(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            tokens = _issue(client, headers, count=3)
            status = client.get(f"{_RECOVERY}/tokens", headers=headers)
            committed = (tmp_path / "deploy" / "governance" / "settings" / "auth.yaml").read_text(
                encoding="utf-8"
            )

        assert len(set(tokens)) == 3
        assert all(token.startswith("dfe_rt_") for token in tokens)
        assert status.status_code == 200, status.text
        assert status.json()["issued"] == 3
        assert status.json()["remaining"] == 3
        assert status.json()["issued_by"] == "alice"
        assert "tokens" not in status.json()
        for token in tokens:
            assert token.rsplit("_", 1)[1] not in committed
        assert committed.count("sha384:") == 3

    def test_a_token_makes_one_admin_and_counts_down(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            tokens = _issue(client, _alice(app, settings), count=2)
            with _audited() as events:
                first = _redeem(client, tokens[0])
                unspent = client.get(f"{_RECOVERY}/tokens", headers=_alice(app, settings))
                session = _bearer(first.json()["access_token"])
                made = _make_admin(client, session, "ops", secrets.token_urlsafe(16))
                reused = _redeem(client, tokens[0])
            status = client.get(f"{_RECOVERY}/tokens", headers=_alice(app, settings))

        assert first.status_code == 200, first.text
        assert first.json()["recovery_session"] is True
        assert first.json()["remaining"] == 1
        # Signed in and no admin made yet, so it isn't spent.
        assert unspent.json()["remaining"] == 2
        assert made.status_code == 200, made.text
        assert (reused.status_code, reused.json()["code"]) == (401, "invalid_recovery_token")
        assert status.json()["remaining"] == 1
        logins = [e for e in events if e["event"] == "auth.recovery_token.login"]
        assert [e["allowed"] for e in logins] == [True, False]
        assert logins[0]["remaining"] == 1

    @pytest.mark.parametrize(
        "token",
        [
            pytest.param("", id="empty"),
            pytest.param("dfe_rt_nope", id="malformed"),
            pytest.param("dfe_ak_00000000_" + "0" * 64, id="api-key-shape"),
            pytest.param(_NO_SUCH_TOKEN, id="unknown"),
        ],
    )
    def test_anything_but_an_issued_token_is_refused_alike(self, tmp_path, token):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            _issue(client, _alice(app, settings), count=1)
            resp = _redeem(client, token)

        assert (resp.status_code, resp.json()["code"]) == (401, "invalid_recovery_token")

    @pytest.mark.parametrize(
        ("throttle", "status"),
        [
            pytest.param({"client_failures": 1}, 429, id="the-address-waits"),
            pytest.param({"username_failures": 1}, 200, id="another-token-is-not-locked"),
        ],
    )
    def test_a_refused_token_is_counted_against_the_address(
        self, tmp_path, monkeypatch, throttle, status
    ):
        freeze_throttle_clock(monkeypatch)
        settings = _settings(tmp_path, gitops=True)
        settings.auth.login_throttle = LoginThrottleSettings(**throttle)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            guess = _redeem(client, _NO_SUCH_TOKEN)
            after = _redeem(client, token)

        assert (guess.status_code, guess.json()["code"]) == (401, "invalid_recovery_token")
        assert after.status_code == status, after.text

    def test_a_wrong_secret_for_a_real_id_is_refused(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            real = _issue(client, _alice(app, settings), count=1)[0]
            forged = real.rsplit("_", 1)[0] + "_" + "0" * 64
            resp = _redeem(client, forged)
            genuine = _redeem(client, real)

        assert (resp.status_code, resp.json()["code"]) == (401, "invalid_recovery_token")
        assert genuine.status_code == 200, genuine.text

    def test_rotation_revokes_the_old_set_and_its_sessions(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            old = _issue(client, headers, count=2)
            session = _token_session(client, old[0])
            new = _issue(client, headers, count=2)
            unused_old = _redeem(client, old[1])
            old_session = _make_admin(client, session, "ops", secrets.token_urlsafe(16))
            fresh = _redeem(client, new[0])

        assert (unused_old.status_code, unused_old.json()["code"]) == (
            401,
            "invalid_recovery_token",
        )
        assert (old_session.status_code, old_session.json()["code"]) == (401, "session_ended")
        assert fresh.status_code == 200, fresh.text

    @pytest.mark.parametrize("count", [0, 21])
    def test_a_set_size_out_of_range_is_refused(self, tmp_path, count):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_RECOVERY}/tokens", json={"count": count}, headers=_alice(app, settings)
            )

        assert resp.status_code == 422, resp.text

    def test_a_non_admin_cannot_issue_or_read_the_set(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            app.state.account_store.create("viewer", MINTED_USER, groups=["dfe-viewers"])
            app.state.group_store.add_member("dfe-viewers", "viewer")
            headers = _headers(app, settings, "viewer")
            issue = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
            read = client.get(f"{_RECOVERY}/tokens", headers=headers)

        assert issue.status_code == 403, issue.text
        assert read.status_code == 403, read.text

    def test_a_remote_the_engine_does_not_push_to_holds_no_tokens(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
        settings.gitops = settings.gitops.model_copy(update={"push": False})
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            issue = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
            read = client.get(f"{_RECOVERY}/tokens", headers=headers)
            redeem = _redeem(client, token)

        assert (issue.status_code, issue.json()["code"]) == (409, "recovery_tokens_unavailable")
        assert (read.status_code, read.json()["code"]) == (409, "recovery_tokens_unavailable")
        assert (redeem.status_code, redeem.json()["code"]) == (401, "invalid_recovery_token")

    def test_without_a_deploy_repo_there_is_nowhere_to_keep_them(self, tmp_path):
        settings = _settings(tmp_path, gitops=False)
        with _booted(settings) as (app, client):
            issue = client.post(
                f"{_RECOVERY}/tokens", json={"count": 1}, headers=_alice(app, settings)
            )
            redeem = _redeem(client, _NO_SUCH_TOKEN)

        assert (issue.status_code, issue.json()["code"]) == (409, "recovery_tokens_unavailable")
        assert (redeem.status_code, redeem.json()["code"]) == (401, "invalid_recovery_token")


class TestIssuingATokenSet:
    """Issuing a set mints a way to make an admin, so it is held as an admin change is (#347)."""

    def test_issuing_needs_a_reauth_grant(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings, waived=False) as (app, client):
            headers = _alice(app, settings)
            refused = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
            grant = client.post(
                "/api/v1/auth/reauth",
                json={"kind": "setting", "password": MINTED_USER, "target": "recovery-tokens"},
                headers=headers,
            )
            opened = client.post(
                f"{_RECOVERY}/tokens",
                json={"count": 1},
                headers={**headers, REAUTH_HEADER: grant.json()["grant"]},
            )

        assert (refused.status_code, refused.json()["code"]) == (403, "reauth_required")
        assert grant.status_code == 200, grant.text
        assert opened.status_code == 201, opened.text

    def test_a_role_with_account_write_but_not_admin_cannot_issue(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            role = client.post(
                "/api/v1/auth/roles",
                json={"name": "helpdesk", "permissions": ["account:read", "account:write"]},
                headers=_alice(app, settings),
            )
            assert role.status_code in (200, 201), role.text
            app.state.group_store.create("helpdesk-team", ["helpdesk"], members=["hd"])
            app.state.account_store.create("hd", MINTED_USER, groups=["helpdesk-team"])
            headers = _headers(app, settings, "hd")
            # The role holds what the route's own permission check asks for.
            listed = client.get(_ACCOUNTS, headers=headers)
            resp = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
            issued = recovery_tokens.status(app.state.gitcrud).issued

        assert listed.status_code == 200, listed.text
        assert resp.status_code == 403, resp.text
        assert issued == 0

    def test_on_a_direct_commit_deployment_the_set_is_live_at_once(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_RECOVERY}/tokens", json={"count": 1}, headers=_alice(app, settings)
            )
            redeemed = _redeem(client, resp.json()["tokens"][0])

        assert resp.status_code == 201, resp.text
        assert resp.json()["live"] is True
        assert resp.json()["git"]["merged"] is True
        assert redeemed.status_code == 200, redeemed.text

    def test_on_a_review_deployment_the_set_waits_on_the_pull_request(self, tmp_path):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            forge = _RecordingForge()
            app.state.forge = forge
            resp = client.post(
                f"{_RECOVERY}/tokens", json={"count": 2}, headers=_alice(app, settings)
            )
            redeemed = _redeem(client, resp.json()["tokens"][0])
            on_main = recovery_tokens.status(app.state.gitcrud).issued

        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert len(body["tokens"]) == 2
        assert body["live"] is False
        assert (body["git"]["committed"], body["git"]["merged"]) == (True, False)
        assert body["git"]["pending"]["pr_url"] == _PR_URL
        assert len(forge.opened) == 1
        # Main holds no set until the review merges, so no token from it works yet.
        assert on_main == 0
        assert (redeemed.status_code, redeemed.json()["code"]) == (401, "invalid_recovery_token")


_AUTH_YAML = "governance/settings/auth.yaml"
_USE_YAML = "governance/settings/recovery_token_use.yaml"


def _on_branch(app: FastAPI, branch: str) -> str:
    """The settings file as *branch* carries it."""
    with Repo(str(app.state.gitcrud.repo_path)) as repo:
        head = repo[repo.refs[Ref(f"refs/heads/{branch}".encode())]]
        assert isinstance(head, Commit)
        tree = repo[head.tree]
        assert isinstance(tree, Tree)
        _, sha = tree.lookup_path(repo.__getitem__, _AUTH_YAML.encode())
        blob = repo[sha]
        assert isinstance(blob, Blob)
        return blob.data.decode()


# What happens on a review deployment, and the issue whose set then waits on review.
# "merge-N" puts issue N's copy of the settings on main, and "merge-0" the one before any.
_SETS = {
    "none-issued": ([], None),
    "issued": (["issue"], 1),
    "issued-twice": (["issue", "issue"], 2),
    "merged": (["issue", "merge-1"], None),
    "merged-and-a-token-used": (["issue", "merge-1", "redeem"], None),
    "older-than-the-one-merged": (["issue", "issue", "merge-2"], None),
    "one-merged-and-another-issued": (["issue", "merge-1", "issue"], 2),
    "rolled-back": (["issue", "merge-1", "merge-0"], None),
    "closed": (["issue", "close"], None),
    "beside-a-password-review": (["reset"], None),
    "with-a-password-change-waiting-too": (["issue", "reset"], 1),
}


class TestTheSetWaitingOnReview:
    """The token status names the review a new set waits on, until main has had that set."""

    @pytest.mark.parametrize("forge", [True, False], ids=["forge", "no-forge"])
    @pytest.mark.parametrize("case", _SETS)
    def test_the_status_names_it(self, tmp_path, case, forge):
        steps, waiting = _SETS[case]
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            app.state.forge = _RecordingForge() if forge else None
            headers = _alice(app, settings)
            gc = app.state.gitcrud
            copies = [(gc.repo_path / _AUTH_YAML).read_text(encoding="utf-8")]
            branches: list[str] = []
            tokens: list[str] = []
            for step in steps:
                if step == "issue":
                    resp = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
                    assert resp.status_code == 201, resp.text
                    tokens += resp.json()["tokens"]
                    branches.append(resp.json()["git"]["pending"]["branch"])
                    copies.append(_on_branch(app, branches[-1]))
                elif step == "reset":
                    _reset(client, headers, "breakglass", secrets.token_urlsafe(16))
                elif step == "redeem":
                    assert _redeem(client, tokens[0]).status_code == 200
                elif step == "close":
                    with Repo(str(gc.repo_path)) as repo:
                        del repo.refs[Ref(f"refs/heads/{branches[-1]}".encode())]
                else:
                    version = int(step.removeprefix("merge-"))
                    gc.repo.publish({_AUTH_YAML: copies[version]}, "merge")

            resp = client.get(f"{_RECOVERY}/tokens", headers=headers)

        assert resp.status_code == 200, resp.text
        pending = resp.json()["pending"]
        if waiting is None:
            assert pending is None
            return
        assert pending["branch"] == branches[waiting - 1]
        assert pending["pr_url"] is None
        if forge:
            assert pending["command"] is None
        else:
            assert f"git merge --no-ff {pending['branch']}" in pending["command"]


class TestTokensBesideSettingsThatDoNotLoad:
    """An earlier version of the file could bring a used token back, so none is read."""

    @pytest.mark.parametrize(
        ("file", "content"),
        [
            pytest.param(_AUTH_YAML, _BAD_DATE, id="settings-bad-date"),
            pytest.param(_AUTH_YAML, "- a\n", id="settings-list"),
            pytest.param(_USE_YAML, _BAD_DATE, id="use-bad-date"),
            pytest.param(_USE_YAML, "- a\n", id="use-list"),
            pytest.param(_USE_YAML, "[]\n", id="use-empty-list"),
            pytest.param(_USE_YAML, "", id="use-emptied"),
            pytest.param(f"{_USE_YAML}/a.yaml", "a: 1\n", id="use-folder"),
            pytest.param(_USE_YAML, 'note: "a\\x85b"\n', id="use-not-writable"),
            pytest.param(_USE_YAML, "12345678:\n  used_at: x\n", id="use-number-id"),
        ],
    )
    def test_no_token_or_token_session_works(self, tmp_path, file, content):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            tokens = _issue(client, headers, count=2)
            session = _token_session(client, tokens[0])
            replaced = [_USE_YAML] if file.startswith(f"{_USE_YAML}/") else None
            app.state.gitcrud.repo.publish({}, "edit", deletions=replaced)
            app.state.gitcrud.repo.publish({file: content}, "edit")

            redeemed = _redeem(client, tokens[1])
            answers = [
                client.get(f"{_RECOVERY}/tokens", headers=headers),
                client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers),
                _make_admin(client, session, "bob", MINTED_USER),
                client.post("/api/v1/auth/logout", headers=session),
            ]

            assert app.state.account_store.get("bob") is None
            held = (app.state.gitcrud.repo_path / file).read_text(encoding="utf-8")

        assert [resp.status_code for resp in (redeemed, *answers)] == [503] * 5
        # The sign-in is anonymous, so what is wrong with the file is not in the answer.
        assert redeemed.json()["detail"] == (
            "Recovery tokens don't work until the deploy repo's auth settings are fixed"
        )
        assert held == content


def _pushing(tmp_path: Path, settings: DFESettings) -> Path:
    """Give *settings* a deploy remote to push to, and return it."""
    remote, branch = seeded_remote(tmp_path)
    settings.gitops = GitopsSettings(
        enabled=True,
        repo_url=str(remote),
        branch=branch,
        local_path=str(tmp_path / "deploy"),
        push=True,
        mode=settings.gitops.mode,
    )
    return remote


def _refuse_push(refspec: bytes) -> None:
    raise GitopsRefusedError("the remote refused the push -- protected branch")


def _merge(clone: Path, branch: str) -> subprocess.CompletedProcess[str]:
    """``git merge`` of the review *branch* into the clone's main, as the operator runs it."""
    identity = ["-c", "user.name=op", "-c", "user.email=op@example.com"]
    # The host's git config can ask for a signed commit, or run hooks.
    alone = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-C", str(clone), *identity, "merge", "--no-ff", "-m", "review", branch],
        env=alone,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


class TestATokenUsedWhileANewSetWaits:
    """Rotating after a leak must not be blocked by whoever holds an old token."""

    @pytest.mark.parametrize("sign_out", [False, True], ids=["signed-in", "signed-out"])
    def test_the_review_still_merges(self, tmp_path, sign_out):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        with _booted(settings) as (app, client):
            app.state.forge = None
            headers = _alice(app, settings)
            clone = app.state.gitcrud.repo_path

            def _set() -> tuple[list[str], str]:
                resp = client.post(f"{_RECOVERY}/tokens", json={"count": 2}, headers=headers)
                assert resp.status_code == 201, resp.text
                return resp.json()["tokens"], resp.json()["git"]["pending"]["branch"]

            old, first_review = _set()
            assert _merge(clone, first_review).returncode == 0
            new, second_review = _set()
            session = _token_session(client, old[0])
            if sign_out:
                assert client.post("/api/v1/auth/logout", headers=session).status_code < 300
            merged = _merge(clone, second_review)
            fresh = _redeem(client, new[0])
            revoked = _redeem(client, old[1])

        assert merged.returncode == 0, merged.stdout + merged.stderr
        assert fresh.status_code == 200, fresh.text
        assert revoked.status_code == 401, revoked.text


class TestARefusedPush:
    """A deploy repo that won't take the engine's push, as a protected branch won't."""

    def test_a_sign_in_answers_503_and_leaves_the_token_unused(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            with monkeypatch.context() as patched, _audited() as events:
                patched.setattr(app.state.gitcrud.repo, "_push_refspec", _refuse_push)
                refused = _redeem(client, token)
            later = _redeem(client, token)

        assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")
        assert "git identity can push" in refused.json()["detail"]
        logins = [e["allowed"] for e in events if e["event"] == "auth.recovery_token.login"]
        assert logins == [False]
        assert later.status_code == 200, later.text

    def test_a_sign_in_the_remote_fails_otherwise_answers_503(self, tmp_path, monkeypatch):
        def _fail(refspec: bytes) -> None:
            raise GitopsRemoteError("authentication failed for the deploy repo")

        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            monkeypatch.setattr(app.state.gitcrud.repo, "_push_refspec", _fail)
            refused = _redeem(client, token)

        assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")
        assert "authentication" not in refused.json()["detail"]

    def test_a_session_that_cannot_be_bound_makes_no_admin(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            session = _token_session(client, token)
            with monkeypatch.context() as patched:
                patched.setattr(app.state.gitcrud.repo, "_push_refspec", _refuse_push)
                refused = _make_admin(client, session, "ops", password)
            made = app.state.account_store.get("ops")
            later = _make_admin(client, session, "ops", password)

        assert refused.status_code == 503, refused.text
        assert made is None
        assert later.status_code == 200, later.text


class TestEveryTokenAttemptIsAudited:
    """A refused attempt is logged whether it was throttled or the settings didn't load."""

    def test_a_throttled_attempt(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (_, client), _audited() as events:
            statuses = [_redeem(client, _NO_SUCH_TOKEN).status_code]
            while statuses[-1] != 429 and len(statuses) < 50:
                statuses.append(_redeem(client, _NO_SUCH_TOKEN).status_code)

        logins = [e for e in events if e["event"] == "auth.recovery_token.login"]
        assert statuses[-1] == 429
        assert len(logins) == len(statuses)

    def test_an_attempt_against_settings_that_do_not_load(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            app.state.gitcrud.repo.publish({_AUTH_YAML: "recovery_tokens: [unclosed\n"}, "x")
            with _audited() as events:
                refused = _redeem(client, token)

        assert refused.status_code == 503, refused.text
        logins = [e["allowed"] for e in events if e["event"] == "auth.recovery_token.login"]
        assert logins == [False]


class TestWhoIssuedAndWhatWasMade:
    def test_an_api_key_cannot_issue_a_set(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            _alice(app, settings)
            _, key = app.state.api_key_store.create("ci", groups=["dfe-admins"])
            resp = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers={"X-API-Key": key})
            issued = recovery_tokens.status(app.state.gitcrud).issued

        assert (resp.status_code, resp.json()["code"]) == (403, "reauth_required")
        assert issued == 0

    @pytest.mark.parametrize(
        ("username", "change"),
        [("ops", "created"), ("alice", "password_reset")],
        ids=["created", "reset"],
    )
    def test_the_audit_names_the_admins_groups(self, tmp_path, username, change):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            session = _token_session(client, _issue(client, headers, count=1)[0])
            with _audited() as events:
                made = _make_admin(client, session, username, secrets.token_urlsafe(16))

        assert made.status_code == 200, made.text
        (event,) = [e for e in events if e["event"] == f"auth.account.{change}"]
        assert event["details"] == {"groups": ["dfe-admins"]}


class _RefusingForge:
    """Refuses every pull request, noting each branch the remote held when asked."""

    def __init__(self, remote: Path) -> None:
        self._remote = remote
        self.pushed: list[str] = []

    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        if f"refs/heads/{head}".encode() in porcelain.ls_remote(str(self._remote)).refs:
            self.pushed.append(head)
        raise ForgeError("the forge refused to open the pull request", status=403)


class TestAReviewThatCannotBeOpened:
    @pytest.mark.parametrize("deletable", [True, False], ids=["deleted", "left-behind"])
    def test_hands_out_no_token_and_says_what_is_left(self, tmp_path, monkeypatch, deletable):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        remote = _pushing(tmp_path, settings)

        def _kept(branch: str) -> None:
            raise GitopsRemoteError("the forge is down")

        with _booted(settings) as (app, client):
            forge = _RefusingForge(remote)
            app.state.forge = forge
            headers = _alice(app, settings)
            before = set(porcelain.ls_remote(str(remote)).refs)
            if not deletable:
                monkeypatch.setattr(app.state.gitcrud.repo, "delete_review_branch", _kept)
            resp = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
            after = set(porcelain.ls_remote(str(remote)).refs)

        assert (resp.status_code, resp.json()["code"]) == (503, "service_unavailable")
        assert "tokens" not in resp.json()
        (head,) = forge.pushed
        left = after - before
        assert left == (set() if deletable else {f"refs/heads/{head}".encode()})
        assert (head in resp.json()["detail"]) is not deletable


def _not_an_admin_group(app: FastAPI) -> None:
    (app.state.group_store._dir / "dfe-admins.yaml").write_text("roles: [", encoding="utf-8")


class TestARefusedRecoverySpendsNothing:
    """Everything is checked before the session is bound or ended."""

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    @pytest.mark.parametrize(
        ("username", "status", "code"),
        [
            pytest.param("Admin", 409, "protected_account", id="admin-other-case"),
            pytest.param("BreakGlass", 409, "protected_account", id="breakglass-other-case"),
            pytest.param("Alice", 409, "conflict", id="account-other-case"),
            pytest.param("ops-deleted", 422, "validation_error", id="deleted-suffix"),
            pytest.param("dora", 409, "org_disabled", id="disabled-org"),
            pytest.param("ozzy", 409, "not_a_local_admin", id="another-org"),
            pytest.param("broken", 409, "conflict", id="account-file-does-not-load"),
        ],
    )
    def test_the_session_still_makes_an_admin(self, tmp_path, kind, username, status, code):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            _alice(app, settings)
            app.state.org_registry.create("closed")
            app.state.org_registry.update("closed", enabled=False)
            app.state.account_store.create("dora", MINTED_USER, groups=["dfe-admins"], org="closed")
            app.state.group_store.add_member("dfe-admins", "dora")
            # Sign-in strips an org account of the admin role.
            app.state.org_registry.create("acme")
            app.state.account_store.create("ozzy", MINTED_USER, groups=["dfe-admins"], org="acme")
            app.state.group_store.add_member("dfe-admins", "ozzy")
            broken = app.state.account_store._dir / "broken.yaml"
            broken.write_text("password_hash: [\n", encoding="utf-8")
            headers = _session_of(kind, app, client, settings)

            refused = _make_admin(client, headers, username, secrets.token_urlsafe(16))
            made = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))

        assert (refused.status_code, refused.json()["code"]) == (status, code), refused.text
        assert made.status_code == 200, made.text

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_an_admin_group_that_does_not_load_makes_no_account(self, tmp_path, kind):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            group_file = app.state.group_store._dir / "dfe-admins.yaml"
            held = group_file.read_text(encoding="utf-8")
            _not_an_admin_group(app)

            refused = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))
            made = app.state.account_store.get("ops")
            group_file.write_text(held, encoding="utf-8")
            later = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))

        assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")
        assert made is None
        assert later.status_code == 200, later.text


def _disk_full(*_args, **_kwargs):
    raise OSError("no space left on device")


class TestARecoveryThatFailsPartWay:
    """A session is bound to its name before the admin is written, and ends once it is made."""

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_a_failed_write_is_sent_again_for_that_name_alone(self, tmp_path, monkeypatch, kind):
        settings = _settings(tmp_path, gitops=True)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            # The account is written, then the group file can't be.
            with monkeypatch.context() as patched:
                patched.setattr(app.state.group_store, "add_member", _disk_full)
                failed = _make_admin(client, headers, "ops", password)
            other = _make_admin(client, headers, "ops2", password)
            finished = _make_admin(client, headers, "ops", password)
            signed_in = _login(client, "ops", password)
            me = client.get("/api/v1/auth/me", headers=_bearer(signed_in.json()["access_token"]))

        assert failed.status_code == 500, failed.text
        assert (other.status_code, other.json()["code"]) == (409, "session_bound")
        assert finished.json() == {"username": "ops", "action": "created"}
        assert "admin" in me.json()["roles"]

    def test_a_session_that_cannot_be_ended_sets_that_admin_again_and_no_other(
        self, tmp_path, monkeypatch
    ):
        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            headers = _session_of("recovery-token", app, client, settings)
            repo = app.state.gitcrud.repo
            push, pushes = repo._push_refspec, []

            def _bind_then_refuse(refspec: bytes) -> None:
                pushes.append(refspec)
                if len(pushes) > 1:
                    _refuse_push(refspec)
                push(refspec)

            with monkeypatch.context() as patched, _audited() as events:
                patched.setattr(repo, "_push_refspec", _bind_then_refuse)
                made = _make_admin(client, headers, "ops", password)
            other = _make_admin(client, headers, "ops2", password)
            again = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))
            over = _make_admin(client, headers, "ops", password)

        assert made.json() == {"username": "ops", "action": "created"}
        assert [
            e["end_published"] for e in events if e["event"] == "auth.recovery.session_end"
        ] == [False]
        assert (other.status_code, other.json()["code"]) == (409, "session_bound")
        assert again.json() == {"username": "ops", "action": "reset"}
        assert (over.status_code, over.json()["code"]) == (401, "session_ended")

    def test_a_break_glass_session_that_cannot_be_ended_sets_that_admin_again_and_no_other(
        self, tmp_path, monkeypatch
    ):
        settings = _settings(tmp_path, gitops=True)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            headers = _breakglass_session(client)
            with monkeypatch.context() as patched, _audited() as events:
                patched.setattr(app.state.account_store, "end_sessions", _disk_full)
                made = _make_admin(client, headers, "ops", password)
                other = _make_admin(client, headers, "ops2", password)
                # The same password signs in to the same session, bound as it was.
                signed_in_again = _make_admin(client, _breakglass_session(client), "ops2", password)
            again = _make_admin(client, headers, "ops", password)
            over = _make_admin(client, headers, "ops", password)
            fresh = _make_admin(client, _breakglass_session(client), "ops2", password)

        assert made.json() == {"username": "ops", "action": "created"}
        assert [
            e["end_published"] for e in events if e["event"] == "auth.recovery.session_end"
        ] == [False]
        assert (other.status_code, other.json()["code"]) == (409, "session_bound")
        assert (signed_in_again.status_code, signed_in_again.json()["code"]) == (
            409,
            "session_bound",
        )
        assert again.json() == {"username": "ops", "action": "reset"}
        assert (over.status_code, over.json()["code"]) == (401, "session_ended")
        assert fresh.json() == {"username": "ops2", "action": "created"}

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_signing_out_waits_for_an_admin_being_written(self, tmp_path, monkeypatch, kind):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            write = recovery._write_admin
            signed_out = threading.Event()
            logout: list = []
            finished_early: list[bool] = []

            def _sign_out() -> None:
                logout.append(client.post("/api/v1/auth/logout", headers=headers))
                signed_out.set()

            leaving = threading.Thread(target=_sign_out)

            def _write_while_signing_out(*args):
                queued = queued_for_turn(app)
                leaving.start()
                wait_until(lambda: queued_for_turn(app) > queued or signed_out.is_set())
                finished_early.append(signed_out.is_set())
                return write(*args)

            monkeypatch.setattr(recovery, "_write_admin", _write_while_signing_out)
            made = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))
            join_or_fail(leaving, seconds=60)

        assert finished_early == [False]
        assert made.status_code == 200, made.text
        assert [resp.status_code for resp in logout] == [204]

    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_a_session_ended_after_it_was_let_in_makes_no_admin(self, tmp_path, monkeypatch, kind):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            checked = recovery._refuse_target

            def _ended_meanwhile(request, username, bound):
                found = checked(request, username, bound)
                if kind == "breakglass":
                    app.state.account_store.end_sessions(breakglass.USERNAME)
                else:
                    claims = jwt.decode(
                        headers["Authorization"].removeprefix("Bearer "),
                        options={"verify_signature": False},
                    )
                    token_id = claims["sub"].removeprefix(recovery_tokens.SUBJECT_PREFIX)
                    recovery_tokens.end_session(app.state.gitcrud, token_id, "peer")
                return found

            monkeypatch.setattr(recovery, "_refuse_target", _ended_meanwhile)
            resp = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))
            made = app.state.account_store.get("ops")

        assert (resp.status_code, resp.json()["code"]) == (401, "session_ended")
        assert made is None


def _land_then_go_silent(patched: pytest.MonkeyPatch, repo: GitopsRepo) -> None:
    """The next push reaches the forge, its answer is lost and the forge can't be asked."""
    push = repo._push_refspec

    def _silent(*, write: bool) -> dict[bytes, bytes]:
        raise GitopsUnavailableError("gitops deploy repo unreachable")

    def _lands_unanswered(refspec: bytes) -> None:
        push(refspec)
        patched.setattr(repo, "_fetch_refs", _silent)
        raise GitopsUnavailableError("gitops deploy repo unreachable")

    patched.setattr(repo, "_push_refspec", _lands_unanswered)


class TestIssuingATokenSetWithItsAnswerLost:
    """A push that can't be checked may have issued a set nobody was shown."""

    @pytest.mark.parametrize("env", [DEV, PROD], ids=["main", "review"])
    def test_says_it_is_not_known_whether_the_set_was_issued(self, tmp_path, monkeypatch, env):
        settings = _settings(tmp_path, gitops=True, env=env)
        remote = _pushing(tmp_path, settings)
        with _booted(settings) as (app, client):
            app.state.forge = _RecordingForge()
            headers = _alice(app, settings)
            with monkeypatch.context() as patched:
                _land_then_go_silent(patched, app.state.gitcrud.repo)
                resp = client.post(f"{_RECOVERY}/tokens", json={"count": 1}, headers=headers)
            status = client.get(f"{_RECOVERY}/tokens", headers=headers).json()
            refs = porcelain.ls_remote(str(remote)).refs

        assert (resp.status_code, resp.json()["code"]) == (503, "change_unconfirmed")
        detail = resp.json()["detail"]
        assert "isn't known whether the set was issued" in detail
        assert "issued_at" in detail
        assert "pending" in detail
        branches = [r.decode().removeprefix("refs/heads/") for r in refs if b"/dfe/" in r]
        if env == PROD:
            (branch,) = branches
            assert branch in detail
            assert status["pending"]["branch"] == branch
        else:
            assert branches == []
            assert status["issued"] == 1


class TestARecoveryIsRecordedAndCanBeSwitchedOff:
    @pytest.mark.parametrize("kind", ["breakglass", "recovery-token"])
    def test_the_admin_is_audited_though_ending_the_session_fails(
        self, tmp_path, monkeypatch, kind
    ):
        async def _fail(*_args, **_kwargs):
            raise RuntimeError("the index is locked")

        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            monkeypatch.setattr(recovery, "end_caller_sessions", _fail)
            with _audited() as events:
                resp = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))

        assert resp.status_code == 500, resp.text
        assert [e["username"] for e in events if e["event"] == "auth.recovery.admin"] == ["ops"]
        assert [e["target_user"] for e in events if e["event"] == "auth.account.created"] == ["ops"]

    @pytest.mark.parametrize(
        ("kind", "status"),
        [pytest.param("breakglass", 403), pytest.param("recovery-token", 200)],
    )
    def test_turning_break_glass_off_stops_its_open_session_alone(self, tmp_path, kind, status):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _session_of(kind, app, client, settings)
            switch_breakglass(app.state.gitcrud, False, "tester")
            resp = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))
            made = app.state.account_store.get("ops")

        assert resp.status_code == status, resp.text
        assert (made is None) is (status == 403)
        if status == 403:
            assert resp.json()["code"] == "breakglass_disabled"


@contextlib.contextmanager
def _logged() -> Generator[list[str]]:
    """Every line the block logs, as a sink writes it, with its fields."""
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(f"{m} {m.record['extra']}"), level="DEBUG")
    try:
        yield lines
    finally:
        logger.remove(sink)


class TestADamagedAccountFile:
    def test_none_of_its_text_is_logged(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            store = app.state.account_store
            store.create("ops", MINTED_USER, groups=["dfe-admins"])
            digest = present(store.get("ops")).password_hash
            path = store._dir / "ops.yaml"
            line = f"password_hash: {digest}"
            text = path.read_text(encoding="utf-8")
            # A key held twice doesn't parse, and the parser's error quotes it.
            path.write_text(text.replace(line, f"{line}\n{line}"), encoding="utf-8")
            recovering = _breakglass_session(client)
            with _logged() as lines:
                answered = [
                    _login(client, "ops", MINTED_USER),
                    client.get(f"{_ACCOUNTS}/ops", headers=headers),
                    client.get(_ACCOUNTS, headers=headers),
                    _make_admin(client, recovering, "ops", secrets.token_urlsafe(16)),
                ]

        assert [resp.status_code for resp in answered] == [401, 409, 200, 409]
        assert any("ops.yaml" in line for line in lines)
        assert [line for line in lines if digest in line] == []

    def test_any_other_fault_is_logged_with_its_traceback(self, tmp_path, monkeypatch):
        def _fail(*_args, **_kwargs):
            raise RuntimeError("the disk went away")

        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            headers = _alice(app, settings)
            monkeypatch.setattr(app.state.account_store, "list", _fail)
            with _logged() as lines:
                resp = client.get(_ACCOUNTS, headers=headers)

        assert resp.status_code == 500, resp.text
        assert any("Traceback" in line and "the disk went away" in line for line in lines)


class TestTheDeployRepoFailingARecovery:
    @pytest.mark.parametrize("route", ["admin", "logout"])
    def test_a_failure_the_engine_cannot_retry_answers_503(self, tmp_path, monkeypatch, route):
        def _fail(refspec: bytes) -> None:
            raise GitopsRemoteError("authentication failed for the deploy repo")

        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        with _booted(settings) as (app, client):
            headers = _session_of("recovery-token", app, client, settings)
            monkeypatch.setattr(app.state.gitcrud.repo, "_push_refspec", _fail)
            if route == "admin":
                resp = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))
            else:
                resp = client.post("/api/v1/auth/logout", headers=headers)

        assert (resp.status_code, resp.json()["code"]) == (503, "service_unavailable")
        assert "authentication" not in resp.json()["detail"]

    def test_an_anonymous_sign_in_is_not_told_the_repo_address(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path, gitops=True)
        remote = _pushing(tmp_path, settings)

        def _unreachable(refspec: bytes) -> None:
            exc = GitopsUnavailableError("gitops deploy repo unreachable")
            exc.remote = str(remote)
            raise exc

        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            with monkeypatch.context() as patched:
                patched.setattr(app.state.gitcrud.repo, "_push_refspec", _unreachable)
                refused = _redeem(client, token)
            later = _redeem(client, token)

        assert refused.status_code == 503, refused.text
        assert "remote" not in refused.json()
        assert str(remote) not in refused.text
        assert refused.headers["Retry-After"]
        # Never pushed, so never spent.
        assert later.status_code == 200, later.text

    def test_a_sign_in_whose_push_answer_is_lost_still_opens(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            repo = app.state.gitcrud.repo
            push = repo._push_refspec

            def _answer_lost(refspec: bytes) -> None:
                push(refspec)
                raise GitopsUnavailableError("gitops deploy repo unreachable")

            monkeypatch.setattr(repo, "_push_refspec", _answer_lost)
            opened = _redeem(client, token)

        assert opened.status_code == 200, opened.text

    def test_a_sign_in_that_landed_and_could_not_be_checked_can_be_made_again(
        self, tmp_path, monkeypatch
    ):
        settings = _settings(tmp_path, gitops=True)
        _pushing(tmp_path, settings)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            with monkeypatch.context() as patched:
                _land_then_go_silent(patched, app.state.gitcrud.repo)
                refused = _redeem(client, token)
            later = _redeem(client, token)
            made = _make_admin(client, _bearer(later.json()["access_token"]), "ops", password)
            spent = _redeem(client, token)

        assert refused.status_code == 503, refused.text
        assert later.status_code == 200, later.text
        assert made.status_code == 200, made.text
        assert (spent.status_code, spent.json()["code"]) == (401, "invalid_recovery_token")

    def test_signing_in_again_stops_the_older_session(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        with _booted(settings) as (app, client):
            token = _issue(client, _alice(app, settings), count=1)[0]
            older = _token_session(client, token)
            newer = _token_session(client, token)
            stopped = _make_admin(client, older, "ops", secrets.token_urlsafe(16))
            made = _make_admin(client, newer, "ops", secrets.token_urlsafe(16))

        assert (stopped.status_code, stopped.json()["code"]) == (401, "session_ended")
        assert made.status_code == 200, made.text

    def test_break_glass_makes_an_admin_while_the_forge_is_down(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        remote = _pushing(tmp_path, settings)
        password = secrets.token_urlsafe(16)
        with _booted(settings) as (_app, client):
            headers = _breakglass_session(client)
            remote.rename(tmp_path / "gone.git")
            made = _make_admin(client, headers, "ops", password)
            again = _make_admin(client, headers, "ops2", password)
            signed_in = _logs_in(client, "ops", password)

        assert made.status_code == 200, made.text
        assert (again.status_code, again.json()["code"]) == (401, "session_ended")
        assert signed_in

    def test_another_replica_refuses_a_break_glass_session(self, tmp_path):
        first = _settings(tmp_path, gitops=True)
        remote = _pushing(tmp_path, first)
        second = _settings(tmp_path, gitops=True, auth_sub="auth-b")
        second.gitops = first.gitops.model_copy(update={"local_path": str(tmp_path / "deploy-b")})
        assert remote.exists()
        with _booted(first) as (_app, client):
            headers = _breakglass_session(client)
        with _booted(second) as (_app, client):
            resp = _make_admin(client, headers, "ops", secrets.token_urlsafe(16))

        assert (resp.status_code, resp.json()["code"]) == (401, "session_ended")


@pytest.mark.parametrize("username", ["admin", "breakglass"])
def test_a_reset_the_remote_refused_is_finished_by_the_same_request(
    tmp_path, monkeypatch, username
):
    settings = _settings(tmp_path, gitops=True)
    _pushing(tmp_path, settings)
    reset = f"{_ACCOUNTS}/{username}/reset-password"
    with _booted(settings) as (app, client):
        headers = _alice(app, settings)
        with monkeypatch.context() as patched:
            patched.setattr(app.state.gitcrud.repo, "_push_refspec", _refuse_push)
            refused = client.post(reset, json={"new_password": _FIRST}, headers=headers)
        again = client.post(reset, json={"new_password": _FIRST}, headers=headers)
        reused = client.post(reset, json={"new_password": _FIRST}, headers=headers)
        live = app.state.account_store.get(username).password_hash
        published = not account_durability.is_unpublished(app.state.gitcrud, username, live)

    assert refused.status_code == 503, refused.text
    assert again.status_code == 200, again.text
    assert (reused.status_code, reused.json()["code"]) == (400, "password_reused")
    assert published


@pytest.mark.parametrize("kept", [True, False], ids=["admin-in-store", "empty-store"])
def test_an_admin_whose_file_is_repaired_has_the_password_a_start_would_give_it(tmp_path, kept):
    settings = _settings(tmp_path, gitops=True)
    with _booted(settings) as (app, _):
        crud = app.state.gitcrud
        rel = f"{crud.resource_class('accounts').directory}/admin.yaml"
        stored = (crud.repo_path / rel).read_text(encoding="utf-8")
        crud.repo.publish({rel: _BAD_DATE}, "damage")
    settings.auth.local.admin_password = _FIRST
    if not kept:
        settings.auth.auth_dir = str(tmp_path / "rebuilt")
    with _booted(settings) as (app, client):
        crud, store = app.state.gitcrud, app.state.account_store
        given = store.get("admin").password_hash
        account_durability.settle_kept_passwords(crud, store)
        waiting = (dict(store.unpublished), dict(store.unsettled))
        crud.repo.publish({rel: stored}, "repair")
        account_durability.settle_kept_passwords(crud, store)

        assert store.verify_password("admin", _FIRST if kept else MINTED_ADMIN)
        on_main = crud.get("accounts", "admin")["password_hash"]
        assert on_main == store.get("admin").password_hash
        assert (on_main == given) is kept

    assert waiting == (({"admin": given}, {}) if kept else ({}, {"admin": given}))
    assert (store.unpublished, store.unsettled) == ({}, {})


def test_the_break_glass_switch_is_read_off_the_loop_when_an_admin_is_made(tmp_path, monkeypatch):
    settings = _settings(tmp_path, gitops=True)
    on_loop = []
    read = breakglass.is_enabled

    def is_enabled(crud):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return read(crud)

    with _booted(settings) as (_, client):
        session = _breakglass_session(client)
        monkeypatch.setattr(breakglass, "is_enabled", is_enabled)
        made = _make_admin(client, session, "ops", MINTED_USER)

    assert made.status_code == 200, made.text
    assert on_loop
    assert not any(on_loop)
