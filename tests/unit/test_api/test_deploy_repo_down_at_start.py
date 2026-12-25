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

import time
from pathlib import Path

import pytest
from dulwich import porcelain
from dulwich.object_store import tree_lookup_path
from dulwich.objects import Commit
from dulwich.refs import Ref
from fastapi.testclient import TestClient

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.settings import GitopsSettings
from tests.support.accounts import admin_on_its_own_password
from tests.support.deploy_remote import seeded_remote
from tests.support.engine_stack import ADMIN_PASSWORD, api_settings

_NO_CLICKHOUSE = {
    "host": "127.0.0.1",
    "port": 1,
    "username": "default",
    "password": "",
    "secure": False,
}
_RETRY_SECONDS = 0.1
_WITHIN_SECONDS = 30.0
_SOURCE = {
    "source": "lost-write",
    "match": {"field": "tags.collector.type", "value": "lost-write"},
    "header": {"type": "timeseries", "version": "1.0.0"},
    "schema_config": {"engine": "MergeTree"},
}
_STORED_AT = "config/sources/lost-write.yaml"


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.rglob("*") if p.is_file())


def _wait_for_pushed(remote: Path, path: str) -> bool:
    """Whether *remote*'s master comes to hold *path* in time."""
    deadline = time.monotonic() + _WITHIN_SECONDS
    while time.monotonic() < deadline:
        with porcelain.open_repo_closing(str(remote)) as repo:
            commit = repo[repo.refs[Ref(b"refs/heads/master")]]
            assert isinstance(commit, Commit)
            tree = commit.tree
            try:
                tree_lookup_path(repo.get_object, tree, path.encode())
                return True
            except KeyError:
                time.sleep(_RETRY_SECONDS)
    return False


@pytest.mark.parametrize("clone_dir_exists", [False, True], ids=["no-dir", "empty-mount"])
def test_the_engine_takes_up_a_deploy_repo_that_appears_after_start(
    tmp_path: Path, clone_dir_exists: bool
):
    forge = tmp_path / "forge" / "remote.git"
    clone = tmp_path / "deploy"
    if clone_dir_exists:
        clone.mkdir()
    settings = api_settings(ch_params=_NO_CLICKHOUSE, database="dfe", tmp_path=tmp_path)
    settings.gitops = GitopsSettings(
        enabled=True,
        local_path=str(clone),
        repo_url=str(forge),
        branch="master",
        mode="solo",
        attach_retry_seconds=_RETRY_SECONDS,
    )
    app = create_app(settings=settings)

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            admin_on_its_own_password(app)
            login = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD},
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            reads = {
                path: client.get(path, headers=headers)
                for path in ("/api/v1/sources", "/api/v1/hunts", "/api/v1/apps")
            }
            write = client.post("/api/v1/sources", headers=headers, json=_SOURCE)
            stored = _files(tmp_path / "sources") + _files(tmp_path / "hunts")

            forge.parent.mkdir()
            remote, branch = seeded_remote(forge.parent)
            assert (remote, branch) == (forge, "master")

            # The startup seeds land in the remote once the engine has the clone.
            seeded = _wait_for_pushed(remote, "governance/actions")
            written = client.post("/api/v1/sources", headers=headers, json=_SOURCE)
            pushed = _wait_for_pushed(remote, _STORED_AT)
    finally:
        _registries.clear()

    assert {path: r.status_code for path, r in reads.items()} == dict.fromkeys(reads, 503)
    assert write.status_code == 503, write.text
    assert stored == []
    assert seeded
    assert written.status_code == 201, written.text
    assert pushed
