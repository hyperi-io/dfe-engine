#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_hunt_schedule_api.py
#  Purpose:      Choosing the hunt schedule mode: who may, what is committed, what is held
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""GET/PUT /api/v1/governance/hunt-schedule over a real deploy repo."""

import errno

import pytest
from dulwich.objects import Commit
from dulwich.refs import local_branch_name
from dulwich.repo import Repo

from dfe_engine.api import deps
from dfe_engine.gitcrud.forge import ForgeError, PullRequest
from dfe_engine.hunts import schedule_mode, schedule_publish
from tests.support.accounts import session_token
from tests.support.org_groups import seed_org_group
from tests.unit.test_api.test_auto_merge_api import (
    _RecordingForge,
    _wire_gitcrud,
    _wire_gitcrud_remote,
)

URL = "/api/v1/governance/hunt-schedule"


def _solo(app, tmp_path):
    gc = _wire_gitcrud(app, tmp_path)
    app.state.settings.gitops.mode = "solo"
    return gc


def _choose(client, headers, mode: str, **params):
    """PUT *mode* over the revision the caller reads, or over any where they may read none."""
    etag = client.get(URL, headers=headers).headers.get("ETag", "*")
    return client.put(URL, json={"mode": mode}, params=params, headers=headers | {"If-Match": etag})


def test_without_a_deploy_repo_the_schedule_is_simple_and_cannot_be_changed(client, admin_headers):
    got = client.get(URL, headers=admin_headers)
    put = _choose(client, admin_headers, "auto_level")

    assert got.status_code == 200, got.text
    assert got.json()["mode"] == "simple"
    assert got.json()["pending_mode"] is None
    assert got.json()["flatness"] is None
    assert put.status_code == 503
    assert put.json()["code"] == "not_configured"


def test_the_default_is_the_simple_schedule(client, app, admin_headers, tmp_path):
    _solo(app, tmp_path)

    body = client.get(URL, headers=admin_headers).json()
    assert (body["mode"], body["mode_error"]) == ("simple", None)


def test_a_choice_is_one_audited_commit_and_repeating_it_makes_none(
    client, app, admin_headers, tmp_path
):
    gc = _solo(app, tmp_path)

    chosen = _choose(client, admin_headers, "auto_level")
    head = gc.head_revision()
    again = _choose(client, admin_headers, "auto_level")

    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["mode"] == "auto_level"
    assert chosen.json()["review_required"] is False
    assert gc.get("gov_settings", "hunts") == {"schedule_mode": "auto_level"}
    assert again.status_code == 200
    assert gc.head_revision() == head
    with Repo(str(tmp_path / "deploy")) as repo:
        commit = repo[repo.head()]
        assert isinstance(commit, Commit)
        message = commit.message.decode()
        # The repo was empty, so one commit has no parent.
        assert commit.parents == []
    assert message.startswith("rbac(hunts): hunt schedule mode auto_level")
    assert "DFE-Actor: admin" in message

    back = _choose(client, admin_headers, "simple")
    assert back.json()["mode"] == "simple"
    assert gc.get("gov_settings", "hunts") == {"schedule_mode": "simple"}


def test_a_production_team_choice_is_held_for_review(client, app, admin_headers, tmp_path):
    forge = _RecordingForge(url="http://forge/pr/11")
    gc, bare = _wire_gitcrud_remote(app, tmp_path, forge)
    with Repo(str(bare)) as repo:
        main_before = repo.refs[local_branch_name(b"main")]

    held = _choose(client, admin_headers, "auto_level")

    assert held.status_code == 200, held.text
    body = held.json()
    assert (body["mode"], body["pending_mode"]) == ("simple", "auto_level")
    assert body["review_required"] is True
    assert body["pr_url"] == "http://forge/pr/11"
    assert body["review_branch"].startswith("dfe/governance/gov_settings-hunts/")
    assert held.headers["X-DFE-Review-Required"] == "true"
    with Repo(str(bare)) as repo:
        assert repo.refs[local_branch_name(b"main")] == main_before

    seen = client.get(URL, headers=admin_headers).json()
    assert (seen["mode"], seen["pending_mode"]) == ("simple", "auto_level")
    assert seen["review_branch"] == body["review_branch"]

    # Asking again while it waits answers as the first ask did, over the same branch.
    repeated = _choose(client, admin_headers, "auto_level")
    assert repeated.headers["X-DFE-Review-Required"] == "true"
    assert repeated.json()["review_branch"] == body["review_branch"]
    with Repo(str(bare)) as repo:
        reviews = [ref for ref in repo.get_refs() if b"gov_settings-hunts" in ref]
    assert len(reviews) == 1
    assert gc.list("gov_settings") == []


class _FailingOnceForge(_RecordingForge):
    """A forge that is down for the first PR asked of it."""

    down = True

    def open_pull_request(self, **pr):
        if self.down:
            self.down = False
            raise ForgeError("forge is down")
        return super().open_pull_request(**pr)


def test_a_review_the_forge_failed_to_open_is_opened_by_asking_again(
    client, app, admin_headers, tmp_path
):
    forge = _FailingOnceForge(url="http://forge/pr/12")
    _wire_gitcrud_remote(app, tmp_path, forge)

    failed = _choose(client, admin_headers, "auto_level")
    assert (failed.status_code, failed.json()["code"]) == (503, "change_unconfirmed")
    again = _choose(client, admin_headers, "auto_level")

    assert again.json()["pr_url"] == "http://forge/pr/12", again.text
    assert len(forge.calls) == 1


class _UnreadableForge(_RecordingForge):
    """A forge that opens a PR and then refuses to look it up."""

    def find_open_pull_request(self, *, head, base):
        raise ForgeError("forge said s3cret-value", status=401)


class _MalformedForge(_RecordingForge):
    """A forge whose answer to the lookup is not the shape it documents."""

    def find_open_pull_request(self, *, head, base):
        raise KeyError("s3cret-value")


class _OpenOnlyForge:
    """A forge that opens a PR and has no lookup."""

    def __init__(self, url: str) -> None:
        self._url = url

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        return PullRequest(number=13, url=self._url, branch=head)


@pytest.mark.parametrize(
    ("forge_cls", "url"),
    [
        (_RecordingForge, "http://forge/pr/13"),
        (_UnreadableForge, None),
        (_MalformedForge, None),
        (_OpenOnlyForge, None),
    ],
)
def test_a_later_read_links_the_review_where_the_forge_answers(
    client, app, admin_headers, tmp_path, forge_cls, url
):
    _wire_gitcrud_remote(app, tmp_path, forge_cls(url="http://forge/pr/13"))
    held = _choose(client, admin_headers, "auto_level").json()

    seen = client.get(URL, headers=admin_headers)

    assert seen.status_code == 200, seen.text
    assert (seen.json()["review_branch"], seen.json()["pr_url"]) == (held["review_branch"], url)


@pytest.mark.parametrize(
    ("forge_cls", "error", "status"),
    [(_UnreadableForge, "ForgeError", 401), (_MalformedForge, "KeyError", None)],
)
def test_a_failed_lookup_logs_its_class_and_status_and_not_its_text(
    client, app, admin_headers, tmp_path, audit_events, forge_cls, error, status
):
    _wire_gitcrud_remote(app, tmp_path, forge_cls(url="http://forge/pr/14"))
    _choose(client, admin_headers, "auto_level")

    client.get(URL, headers=admin_headers)

    (line,) = [e for e in audit_events if e["event"] == "review PR unreadable"]
    assert (line["error"], line["status"]) == (error, status)
    assert "s3cret-value" not in str(line)


class _OnceOnlyForge(_RecordingForge):
    """A forge that refuses a second PR for a branch, and names none in refusing."""

    def open_pull_request(self, **pr):
        if self.calls:
            raise ForgeError("pull request already exists", status=409)
        return super().open_pull_request(**pr)


@pytest.mark.parametrize(
    ("mode", "routed"), [("auto_level", True), ("simple", False)], ids=["asked-again", "unchanged"]
)
def test_a_put_links_the_review_that_is_already_open(
    client, app, admin_headers, tmp_path, mode, routed
):
    _wire_gitcrud_remote(app, tmp_path, _OnceOnlyForge(url="http://forge/pr/15"))
    _choose(client, admin_headers, "auto_level")

    again = _choose(client, admin_headers, mode)

    assert again.status_code == 200, again.text
    assert again.json()["pr_url"] == "http://forge/pr/15"
    assert again.headers.get("X-DFE-PR-Url") == ("http://forge/pr/15" if routed else None)


def test_the_forge_is_not_asked_while_nothing_waits(client, app, admin_headers, tmp_path):
    asked = []

    class _Counting(_RecordingForge):
        def find_open_pull_request(self, *, head, base):
            asked.append(head)

    _wire_gitcrud_remote(app, tmp_path, _Counting())

    assert client.get(URL, headers=admin_headers).status_code == 200
    assert asked == []


def test_a_review_with_no_forge_is_held_on_a_branch(client, app, admin_headers, tmp_path):
    gc, _bare = _wire_gitcrud_remote(app, tmp_path, None)

    held = _choose(client, admin_headers, "auto_level")

    assert held.status_code == 200, held.text
    body = held.json()
    assert (body["pending_mode"], body["pr_url"]) == ("auto_level", None)
    assert body["review_branch"].startswith("dfe/governance/gov_settings-hunts/")
    assert held.headers["X-DFE-Review-Required"] == "true"
    assert gc.list("gov_settings") == []


@pytest.mark.parametrize("mode", ["simple", "auto_level"])
@pytest.mark.parametrize(
    "content",
    [
        "schedule_mode: [",
        "- auto_level\n",
        "schedule_mode: auto-level\nowner: ops\n",
        "schedule_mode: auto_level\nsince: 2026-13-45\n",
    ],
    ids=["not_yaml", "not_a_mapping", "unknown_mode_beside_another_key", "unbuildable_value"],
)
def test_a_bad_settings_file_reads_simple_says_so_and_a_put_rewrites_it(
    client, app, admin_headers, tmp_path, content, mode
):
    gc = _solo(app, tmp_path)
    gc.repo.publish({"governance/settings/hunts.yaml": content}, "a hand edit")

    seen = client.get(URL, headers=admin_headers).json()
    put = _choose(client, admin_headers, mode)

    assert seen["mode"] == "simple"
    assert "governance/settings/hunts.yaml" in seen["mode_error"]
    assert put.status_code == 200, put.text
    assert (put.json()["mode"], put.json()["mode_error"]) == (mode, None)
    kept = {"owner": "ops"} if "owner" in content else {}
    assert gc.get("gov_settings", "hunts") == {"schedule_mode": mode, **kept}


def test_a_settings_file_that_cant_be_read_says_so_and_a_put_rewrites_it(
    client, app, admin_headers, tmp_path, monkeypatch
):
    gc = _solo(app, tmp_path)
    gc.repo.publish(
        {"governance/settings/hunts.yaml": "schedule_mode: auto_level\n"}, "a hand edit"
    )
    monkeypatch.setattr(schedule_mode, "_last", schedule_mode.StoredMode())

    def refuse(_text):
        raise OSError(errno.EIO, "Input/output error")

    # The engine's read alone fails, so the write that repairs the file still lands.
    monkeypatch.setattr(schedule_mode, "yaml_load_string", refuse)

    seen = client.get(URL, headers=admin_headers).json()
    put = _choose(client, admin_headers, "simple")

    assert seen["mode"] == "simple"
    assert seen["mode_error"] == "governance/settings/hunts.yaml can't be read: Input/output error"
    assert put.status_code == 200, put.text
    assert gc.get("gov_settings", "hunts") == {"schedule_mode": "simple"}


def test_a_write_that_cant_be_stored_keeps_the_other_settings(client, app, admin_headers, tmp_path):
    gc = _solo(app, tmp_path)
    content = 'schedule_mode: simple\nowner: "\\x85"\n'
    gc.repo.publish({"governance/settings/hunts.yaml": content}, "a hand edit")

    put = _choose(client, admin_headers, "auto_level")

    assert put.status_code == 500, put.text
    assert gc.get("gov_settings", "hunts") == {"schedule_mode": "simple", "owner": "\x85"}


def test_a_change_landing_between_the_read_and_the_write_is_not_written_over(
    client, app, admin_headers, tmp_path, monkeypatch
):
    gc = _solo(app, tmp_path)
    # A repo with no commit has no revision to bind the write to.
    gc.repo.publish({"README.md": "seed\n"}, "seed")
    write = gc.set_key

    def _beaten(*args, **kwargs):
        monkeypatch.setattr(gc, "set_key", write)
        gc.put("gov_settings", "hunts", {"schedule_mode": "auto_level"}, "another")
        return write(*args, **kwargs)

    monkeypatch.setattr(gc, "set_key", _beaten)

    refused = _choose(client, admin_headers, "auto_level")

    assert refused.status_code == 412, refused.text


@pytest.fixture
def org_admins(client, app, admin_headers, api_settings) -> dict[str, dict[str, str]]:
    """Headers for the admin of one org: the org_admin role, and the admin role held there."""
    created = client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
    assert created.status_code == 201, created.text
    headers = {}
    for user, role in (("acme-org-admin", "org_admin"), ("acme-full-admin", "admin")):
        app.state.account_store.create(user, f"pw-{user}")
        seed_org_group(app=app, members=[user], name=f"{user}-ops", roles=[role], scope="org:acme")
        token = session_token(app, api_settings, {"sub": user, "org_id": "default"})
        headers[role] = {"Authorization": f"Bearer {token}"}
    return headers


@pytest.mark.parametrize("role", ["org_admin", "admin"])
def test_an_org_admin_may_not_change_the_mode(client, app, org_admins, tmp_path, role):
    gc = _solo(app, tmp_path)

    refused = _choose(client, org_admins[role], "auto_level")

    assert refused.status_code == 403, refused.text
    assert gc.list("gov_settings") == []


def test_a_reader_of_hunts_sees_the_mode_but_may_not_change_it(
    client, app, viewer_headers, tmp_path
):
    gc = _solo(app, tmp_path)

    seen = client.get(URL, headers=viewer_headers)
    refused = _choose(client, viewer_headers, "auto_level")

    assert seen.status_code == 200, seen.text
    assert seen.json()["mode"] == "simple"
    assert refused.status_code == 403
    assert gc.list("gov_settings") == []


def test_an_unknown_mode_is_refused(client, app, admin_headers, tmp_path):
    _solo(app, tmp_path)

    assert _choose(client, admin_headers, "sideways").status_code == 422


@pytest.mark.parametrize(
    ("if_match", "status"),
    [pytest.param(None, 428, id="no_revision"), pytest.param('"stale"', 412, id="stale")],
)
def test_a_choice_over_no_revision_or_a_stale_one_commits_nothing(
    client, app, admin_headers, tmp_path, if_match, status
):
    gc = _solo(app, tmp_path)
    headers = admin_headers | ({"If-Match": if_match} if if_match else {})

    refused = client.put(URL, json={"mode": "auto_level"}, headers=headers)

    assert refused.status_code == status, refused.text
    assert gc.list("gov_settings") == []


def test_a_dry_run_says_whether_the_put_would_write_and_writes_nothing(
    client, app, admin_headers, tmp_path
):
    gc = _solo(app, tmp_path)

    other = _choose(client, admin_headers, "auto_level", dry_run="true").json()
    same = _choose(client, admin_headers, "simple", dry_run="true").json()

    assert (other["mode"], other["would_change"]) == ("simple", True)
    assert (same["mode"], same["would_change"]) == ("simple", False)
    assert gc.list("gov_settings") == []


def test_a_waiting_review_is_shown_and_a_put_of_the_stored_mode_writes_nothing(
    client, app, admin_headers, tmp_path
):
    _gc, bare = _wire_gitcrud_remote(app, tmp_path, None)
    held = _choose(client, admin_headers, "auto_level").json()
    with Repo(str(bare)) as repo:
        refs = sorted(repo.get_refs())

    dry = _choose(client, admin_headers, "simple", dry_run="true").json()
    real = _choose(client, admin_headers, "simple")

    assert dry["would_change"] is False
    assert "X-DFE-Review-Required" not in real.headers
    assert real.json()["review_branch"] == held["review_branch"]
    assert real.json()["pending_mode"] == "auto_level"
    with Repo(str(bare)) as repo:
        assert sorted(repo.get_refs()) == refs


def test_a_held_repair_of_a_bad_file_shows_as_waiting(client, app, admin_headers, tmp_path):
    gc, _bare = _wire_gitcrud_remote(app, tmp_path, None)
    gc.repo.publish({"governance/settings/hunts.yaml": "schedule_mode: sideways\n"}, "a hand edit")

    held = _choose(client, admin_headers, "simple").json()
    seen = client.get(URL, headers=admin_headers).json()

    assert seen["mode_error"] is not None
    assert (seen["pending_mode"], seen["review_branch"]) == ("simple", held["review_branch"])


@pytest.mark.parametrize(
    ("posture", "hunts_folder", "want"),
    [
        pytest.param("direct", True, ["auto_level"], id="direct_once_in_the_new_mode"),
        pytest.param("held", True, [], id="held_publishes_nothing"),
        pytest.param("direct", False, [], id="no_hunts_folder_publishes_nothing"),
    ],
)
def test_a_put_publishes_the_schedule_only_where_the_runner_would_read_it(
    client, app, admin_headers, tmp_path, monkeypatch, posture, hunts_folder, want
):
    if posture == "direct":
        gc, forge = _solo(app, tmp_path), None
    else:
        forge = _RecordingForge()
        gc, _bare = _wire_gitcrud_remote(app, tmp_path, forge)
    if hunts_folder:
        gc.repo.publish({"config/hunts/.keep": ""}, "a hunts folder")

    class _ClickHouse:
        def query(self, _sql):
            pass

    published: list[str] = []

    def _publish(_client, _db, _specs, _settings, *, mode):
        published.append(mode.value)
        return 0

    monkeypatch.setattr(schedule_publish, "publish_hunt_schedule", _publish)
    monkeypatch.setattr(deps, "get_interactive_clickhouse_client", lambda _settings: _ClickHouse())
    # The engine's own wiring, which is what gives each publish the stored mode.
    deps.shutdown_registries()
    deps.bootstrap_registries(app.state.settings, gitcrud=gc, forge=forge)

    put = _choose(client, admin_headers, "auto_level")
    deps._registries["hunt_schedule"].close()

    assert put.status_code == 200, put.text
    assert published == want
