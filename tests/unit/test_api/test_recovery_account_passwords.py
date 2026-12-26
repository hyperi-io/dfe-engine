#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_recovery_account_passwords.py
#  Purpose:      Changing the admin and break-glass passwords on every deployment shape
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The console's password action on the two recovery accounts, end to end over the API.

Each shape is a booted app over a real local deploy repo and the file secrets
backend: gitops off, a direct-commit deployment, and a review deployment with and
without a forge to open the pull request. A change only counts when it is still
the password after a restart, so most tests boot the engine a second time.

Every password is generated at import: a literal here would be a credential to
whoever copies the fixture next.
"""

import contextlib
import errno
import secrets
import time
from collections.abc import Generator
from pathlib import Path
from typing import Literal

import pytest
from dulwich.repo import Repo
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.auth import account_durability, admin_retirement, breakglass
from dfe_engine.auth.accounts import hash_password, matches_digest
from dfe_engine.auth.auth_settings import AuthSettingsError
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo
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
    ServicesSettings,
    SourceSettings,
)
from tests.support.accounts import session_token
from tests.support.merge_commits import make_head_a_merge
from tests.support.orgs import name_your_org
from tests.support.present import present
from tests.support.reauth import waive_reauth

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
def _booted(settings: DFESettings) -> Generator[tuple[FastAPI, TestClient]]:
    """A started engine. Leaving the block stops it, as a pod being replaced does."""
    app = waive_reauth(create_app(settings=settings))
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
        self, tmp_path, enabled: bool, right: bool, status: int, counted: bool
    ):
        settings = _settings(tmp_path, gitops=True)
        # One failure is enough to make the next sign-in for the name wait.
        settings.auth.login_throttle = LoginThrottleSettings(username_failures=1)
        password = MINTED_BREAKGLASS if right else secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            breakglass.set_enabled(app.state.gitcrud, enabled, "tester")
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

    def test_breakglass_changing_its_own_password_keeps_it(self, tmp_path):
        settings = _settings(tmp_path, gitops=True)
        new = secrets.token_urlsafe(16)
        with _booted(settings) as (app, client):
            resp = client.post(
                f"{_ACCOUNTS}/reset-password",
                json={"current_password": MINTED_BREAKGLASS, "new_password": new},
                headers=_headers(app, settings, "breakglass"),
            )
            assert resp.status_code == 200, resp.text

        rebuilt = _settings(tmp_path, gitops=True, auth_sub="rebuilt-auth")
        with _booted(rebuilt) as (app, client):
            assert _logs_in(client, "breakglass", new)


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
            breakglass.set_enabled(app.state.gitcrud, False, "operator")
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

    @pytest.mark.parametrize("route", ["/breakglass/reset-password", "/reset-password"])
    @pytest.mark.parametrize(
        ("content", "fault"),
        [
            (_BAD_DATE, "the value of a is not valid"),
            ("a: 1\nb: [x\n", "line 3 is not valid"),
            ("- a\n", "it is not a mapping"),
            ("breakglass: off\n", "the value of breakglass is not a mapping"),
            ('note: "a\\x85b"\n', "the entry 'note' can't be written back"),
            ('ok: 1\n"a\\x85b": 1\n', "the entry 'a\\x85b' can't be written back"),
        ],
    )
    def test_a_reset_is_refused_whole_beside_settings_that_cannot_take_it(
        self, tmp_path, route, content, fault
    ):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        file = self._file("breakglass")
        with _booted(settings) as (app, client):
            app.state.gitcrud.repo.publish({file: content}, "edit")
            before = app.state.account_store.get("breakglass")
            own = route == "/reset-password"
            body = {
                "new_password": _FIRST,
                **({"current_password": MINTED_BREAKGLASS} if own else {}),
            }
            headers = _headers(app, settings, "breakglass") if own else _alice(app, settings)

            resp = client.post(f"{_ACCOUNTS}{route}", json=body, headers=headers)

            assert resp.status_code == 503, resp.text
            assert resp.json()["detail"] == f"{file} in the deploy repo can't be changed: {fault}"
            assert app.state.account_store.get("breakglass") == before
            assert (app.state.gitcrud.repo_path / file).read_text(encoding="utf-8") == content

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
            read = GitCrud._read_doc

            def fail(crud, cls, name):
                if name == "auth":
                    raise error
                return read(crud, cls, name)

            monkeypatch.setattr(GitCrud, "_read_doc", fail)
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
            breakglass.set_enabled(app.state.gitcrud, False, "operator")
            app.state.gitcrud.repo.publish({self._file("breakglass"): _BAD_DATE}, "edit")

            resp = _login(client, breakglass.USERNAME, MINTED_BREAKGLASS)

        assert (resp.status_code, resp.json()["code"]) == (403, "breakglass_disabled")
        assert resp.json()["detail"] == (
            "The break-glass account is turned off, because "
            f"{self._file('breakglass')} in the deploy repo could not be read."
        )

    def test_a_start_stops_when_no_version_of_the_settings_loads(self, tmp_path):
        settings = _settings(tmp_path, gitops=True, env=PROD)
        file = self._file("breakglass")
        repo = GitopsRepo(local_path=settings.gitops.local_path, push=False)
        repo.ensure()
        for number in range(2):
            repo.publish({file: f"{_BAD_DATE}b: {number}\n"}, "edit")

        with pytest.raises(AuthSettingsError, match=file), _booted(settings):
            pass

        assert not any((tmp_path / "auth").iterdir())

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
                time.sleep(0.5)
                (warned,) = [e for e in audit_events if e.get("error") == "no route to the forge"]
                assert (warned["account"], list(store.unsettled)) == (username, [username])

                away.undo()
                deadline = time.monotonic() + 20
                while store.unsettled and time.monotonic() < deadline:
                    time.sleep(0.05)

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
