#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_feed_routes.py
#  Purpose:      The feed, item, choice and rule group routes over a real deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Feeds and rule groups are files of the deploy repo, written directly or to review."""

import itertools
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from dulwich.refs import Ref
from dulwich.repo import Repo
from fastapi.testclient import TestClient
from scalo.logger import logger

from dfe_engine import yaml_utils
from dfe_engine.api.v1 import feeds as feeds_module
from dfe_engine.api.v1 import rule_groups as groups_module
from dfe_engine.api.v1 import rule_tunings as tunings_module
from dfe_engine.derived_files import DerivedFiles
from dfe_engine.feeds.change import rule_name
from dfe_engine.feeds.fetch import _snapshot
from dfe_engine.feeds.lease import Held
from dfe_engine.feeds.rule_pass import FeedsLoadingError, PassState, Sources
from dfe_engine.feeds.states import take_hunt_entries
from dfe_engine.feeds.store import (
    log_skipped,
    read_feed_files,
    take_running_rules,
)
from dfe_engine.feeds.types import SourceView
from dfe_engine.gitcrud import engine
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitcrud.routing import pr_branch_name
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.orgs.role_groups import ensure_org_role_groups, org_role_groups
from dfe_engine.packs.record import InstallRecord
from dfe_engine.settings import FieldMapSettings, GitopsSettings
from dfe_engine.sigma.feed_type import SIGMA
from tests.support.deploy_remote import remote_files, seeded_remote, write_meanwhile
from tests.support.feed_pass import pass_now
from tests.support.feed_types import NAME, MadeUpType, NoTrials, item_file
from tests.support.feed_world import Counter, tuning

FEEDS = "/api/v1/feeds"
GROUPS = "/api/v1/rule-groups"
NEW = {"If-None-Match": "*"}
_PREFIXES = ("config/feeds/", "config/rule_groups/", "config/rule_choices/", "config/catalogue/")


class _Forge:
    def __init__(self) -> None:
        self.titles: list[str] = []
        self.shut: set[str] = set()

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.titles.append(title)
        return PullRequest(number=1, url="http://forge/pr/1", branch=head)

    def find_pull_request(self, *, head, base, seconds=None) -> PullRequest:
        shut = head in self.shut
        return PullRequest(number=1, url="http://forge/pr/1", branch=head, closed=shut)


@pytest.fixture
def api_settings(api_settings, tmp_path):
    """The API tests' settings, with a deploy repo that pushes to a remote."""
    remote, branch = seeded_remote(tmp_path)
    api_settings.gitops = GitopsSettings(
        enabled=True,
        mode="solo",
        branch=branch,
        local_path=str(tmp_path / "deploy"),
        push=True,
        repo_url=str(remote),
        converge_interval_seconds=3600,
    )
    api_settings.fieldmap = FieldMapSettings(fieldmaps_dir=str(tmp_path / "field-maps"))
    return api_settings


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    return tmp_path / "remote.git"


@pytest.fixture
def api(app, client: TestClient, customer_orgs, admin_headers) -> TestClient:
    """The client, signed in as an admin, on an engine that reads the made-up type."""
    app.state.sigma_type = app.state.feed_types[SIGMA]
    app.state.feed_types = {NAME: MadeUpType()}
    app.state.rule_trials = NoTrials()
    assert app.state.rule_feeds_pass.close(30)
    client.headers.update(admin_headers)
    return client


def feed_body(**changes: Any) -> dict[str, Any]:
    body = {"type": NAME, "from": "git", "location": "https://93.184.216.34/rules.git"}
    return {**body, **changes}


def put(api: TestClient, path: str, body: dict, *, etag: str | None = None, **query: Any):
    headers = {"If-Match": etag} if etag else NEW
    return api.put(path, json=body, headers=headers, params=query)


def add_feed(api: TestClient, name: str = "core", **changes: Any) -> None:
    response = put(api, f"{FEEDS}/{name}", feed_body(**changes))
    assert response.status_code == 200, response.text


def add_items(app, feed: str, *items: dict[str, Any]) -> None:
    """Store catalogue items as a fetch would."""
    docs = []
    for item in items:
        doc = {"title": item["id"], "body": "reads: []", "path": "a.yaml", **item}
        docs.append(("catalogue", f"{feed}/{item['id']}", doc))
    app.state.gitcrud.put_many(docs, "test", "cfg: items")


def _contents(app) -> dict[str, dict[str, Any]]:
    """Every feed file on main, by class and name, with what it holds."""
    gc = app.state.gitcrud
    kinds = ("feeds", "rule_groups", "rule_tunings", "rule_choices", "catalogue")
    return {f"{kind}/{name}": gc.get(kind, name) for kind in kinds for name in gc.list(kind)}


def add_group(api: TestClient, name: str = "windows", **changes: Any) -> None:
    body = {"feed": "core", "match": {"level": ["high"]}, "orgs": ["org_a"], **changes}
    response = put(api, f"{GROUPS}/{name}", body)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("changes", "headers", "status", "code"),
    [
        pytest.param({}, {}, 428, "precondition_required", id="no_condition"),
        pytest.param({"type": "nope"}, NEW, 422, "unknown_feed_type", id="unknown_type"),
        pytest.param({"every": "5s"}, NEW, 422, None, id="too_often"),
        pytest.param({"location": "file:///etc"}, NEW, 422, None, id="file_url"),
        pytest.param({"location": "https://[r.git"}, NEW, 422, "validation_error", id="no_url"),
        pytest.param(
            {"location": "https://name:pa55/w0rd@git.invalid/x"},
            NEW,
            422,
            "validation_error",
            id="port_in_words",
        ),
        pytest.param(
            {"location": "https://127.0.0.1/r.git"}, NEW, 422, "host_blocked", id="loopback"
        ),
        pytest.param({"from": "files", "location": "/etc"}, NEW, 422, "path_escape", id="outside"),
        pytest.param({"from": "files", "location": "../.."}, NEW, 422, "path_escape", id="climbs"),
        pytest.param({"from": "files", "location": "~/x"}, NEW, 422, "path_escape", id="home"),
        pytest.param({"secret_path": "jwt/key"}, NEW, 422, None, id="secret_elsewhere"),
        pytest.param({"secret_path": "feeds/../jwt/key"}, NEW, 422, None, id="secret_climbs"),
        pytest.param({"secret_path": "feeds/"}, NEW, 422, None, id="secret_prefix_alone"),
        pytest.param({"secret_path": "/feeds/token"}, NEW, 422, None, id="secret_absolute"),
        pytest.param({"subdir": "../x"}, NEW, 422, None, id="subdir_climbs"),
        pytest.param({"surprise": 1}, NEW, 422, None, id="unknown_key"),
    ],
)
def test_a_refused_feed_writes_nothing(api, remote, changes, headers, status, code):
    response = api.put(f"{FEEDS}/core", json=feed_body(**changes), headers=headers)

    assert response.status_code == status, response.text
    if code:
        assert response.json()["code"] == code
    assert remote_files(remote, _PREFIXES) == set()


def test_a_feed_is_kept_as_its_file_and_changed_only_as_read(api, remote):
    add_feed(api)
    read = api.get(f"{FEEDS}/core")
    etag = read.headers["ETag"]

    assert read.json()["feed"]["trial"] == {"days": 7, "max_a_day": 100}
    assert [row["name"] for row in api.get(FEEDS).json()["items"]] == ["core"]
    assert remote_files(remote, _PREFIXES) == {"config/feeds/core.yaml"}
    stale = put(api, f"{FEEDS}/core", feed_body(every="1h"), etag='"000"')
    assert (stale.status_code, stale.json()["code"]) == (412, "etag_mismatch")
    changed = put(api, f"{FEEDS}/core", feed_body(every="1h"), etag=etag)
    assert changed.status_code == 200
    assert api.get(f"{FEEDS}/core").json()["feed"]["every"] == "1h"
    taken = put(api, f"{FEEDS}/CORE", feed_body())
    assert (taken.status_code, taken.json()["code"]) == (409, "name_taken")


def test_a_dry_run_writes_nothing(api, remote):
    response = put(api, f"{FEEDS}/core", feed_body(), dry_run=True)

    assert response.json()["dry_run"] is True
    assert remote_files(remote, _PREFIXES) == set()


def test_a_feed_a_group_names_stays_and_one_it_does_not_goes_whole(api, app, remote):
    add_feed(api)
    add_items(app, "core", {"id": "one", "labels": {"level": "high"}})
    add_group(api)
    assert put(api, f"{FEEDS}/core/items/one/choice", {"off": True}).status_code == 200
    assert "config/rule_choices/core/one.yaml" in remote_files(remote, _PREFIXES)
    etag = api.get(f"{FEEDS}/core").headers["ETag"]

    refused = api.delete(f"{FEEDS}/core", headers={"If-Match": etag})
    assert (refused.status_code, refused.json()["code"]) == (409, "feed_in_use")

    group = api.get(f"{GROUPS}/windows").headers["ETag"]
    assert api.delete(f"{GROUPS}/windows", headers={"If-Match": group}).status_code == 200
    assert api.delete(f"{FEEDS}/core", headers={"If-Match": etag}).status_code == 200
    assert remote_files(remote, _PREFIXES) == set()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        pytest.param({"feed": "absent"}, "unknown_feed", id="no_such_feed"),
        pytest.param({"orgs": []}, "validation_error", id="no_org"),
        pytest.param({"orgs": ["nobody"]}, "unknown_org", id="unknown_org"),
    ],
)
def test_a_group_names_a_feed_and_orgs_that_are_there(api, changes, code):
    add_feed(api)
    body = {"feed": "core", "match": {}, "orgs": ["org_a"], **changes}

    response = put(api, f"{GROUPS}/windows", body)

    assert (response.status_code, response.json()["code"]) == (422, code)


@pytest.mark.parametrize(
    ("group", "asked"),
    [
        pytest.param({"match": {"level": ["high"]}}, ["one"], id="by_label"),
        pytest.param({"match": {"level": ["high", "low"]}}, ["one", "two"], id="either_value"),
        pytest.param({"match": {}}, ["one", "two"], id="empty_is_every_item"),
        pytest.param({"match": None}, [], id="no_match_is_none"),
        pytest.param({"match": None, "include": ["two"]}, ["two"], id="include"),
        pytest.param({"match": {}, "exclude": ["one"]}, ["two"], id="exclude"),
    ],
)
def test_a_preview_lists_what_a_group_asks_for(api, app, group, asked):
    add_feed(api)
    add_feed(api, "other")
    add_items(
        app,
        "core",
        {"id": "one", "labels": {"level": "high"}},
        {"id": "two", "labels": {"level": "low"}},
    )
    add_items(app, "other", {"id": "one"})
    before = _contents(app)

    response = api.post(f"{GROUPS}/preview", json={"feed": "core", "orgs": [], **group})

    assert [item["id"] for item in response.json()["items"]] == asked
    also = {item["id"]: item["also_in"] for item in response.json()["items"]}
    assert also.get("one", ["other"]) == ["other"]
    assert _contents(app) == before


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        pytest.param({}, 422, "empty_choice", id="overrules_nothing"),
        pytest.param(
            {"sources": {"nope": {"org_a": {"limit": 1}}}}, 422, "unknown_source", id="source"
        ),
        pytest.param({"sources": {"main": {"nobody": {"limit": 1}}}}, 422, "unknown_org", id="org"),
        pytest.param({"sources": {"main": {"org_a": {"limit": -1}}}}, 422, None, id="negative"),
    ],
)
def test_a_refused_choice_writes_nothing(api, app, remote, body, status, code):
    add_feed(api)
    add_items(app, "core", {"id": "one"})

    response = api.put(f"{FEEDS}/core/items/one/choice", json=body, headers=NEW)

    assert response.status_code == status, response.text
    if code:
        assert response.json()["code"] == code
    assert not [path for path in remote_files(remote, _PREFIXES) if "choices" in path]


def test_a_choice_is_read_changed_and_taken_back(api, app):
    add_feed(api)
    add_items(app, "core", {"id": "one", "labels": {"level": "high"}})
    add_group(api)
    path = f"{FEEDS}/core/items/one/choice"
    body = {"sources": {"main": {"org_a": {"limit": 5000}}}}

    assert api.get(path).status_code == 404
    assert api.put(path, json=body, headers=NEW).status_code == 200
    read = api.get(path)
    assert read.json()["choice"]["sources"]["main"]["org_a"] == {"limit": 5000, "stop": False}
    [row] = api.get(f"{FEEDS}/core/items").json()["items"]
    assert (row["groups"], row["off"], row["edited"]) == (["windows"], False, False)
    assert api.delete(path, headers={"If-Match": read.headers["ETag"]}).status_code == 200
    assert api.get(path).status_code == 404


@pytest.mark.parametrize("item", ["absent", "_fetch", "a%2F..%2Fb"])
def test_an_item_the_feed_does_not_hold_is_404(api, item):
    add_feed(api)

    assert api.get(f"{FEEDS}/core/items/{item}").status_code == 404


def test_a_reviewing_deployment_writes_a_branch_and_leaves_main(api, app, remote):
    app.state.settings.env = "production"
    app.state.settings.gitops.mode = "team"
    app.state.forge = _Forge()

    response = put(api, f"{FEEDS}/core", feed_body())

    assert response.status_code == 202, response.text
    assert response.headers["X-DFE-Review-Required"] == "true"
    branch = response.json()["review_branch"]
    assert remote_files(remote, _PREFIXES) == set()
    assert remote_files(remote, _PREFIXES, branch=branch) == {"config/feeds/core.yaml"}


def _group_body(**changes: Any) -> dict[str, Any]:
    return {"feed": "core", "match": {"level": ["high"]}, "orgs": ["org_a"], **changes}


@pytest.mark.parametrize(
    ("ask", "other", "times", "status", "code"),
    [
        ("remove feed", ("rule_groups", "late", _group_body()), 1, 409, "feed_in_use"),
        ("remove feed", ("catalogue", "core/late", {"title": "b"}), 1, 200, None),
        ("remove feed", ("feeds", "core", feed_body(enabled=False)), 1, 412, "etag_mismatch"),
        ("remove feed", ("feeds", "other", feed_body()), 99, 503, "deploy_repo_busy"),
        ("add group", ("feeds", "core", None), 1, 422, "unknown_feed"),
        ("add group", ("feeds", "other", feed_body()), 1, 200, None),
        ("add group", ("rule_groups", "New", _group_body()), 1, 409, "name_taken"),
        ("add choice", ("catalogue", "core/one", None), 1, 404, "not_found"),
        ("add choice", ("rule_choices", "core/one", {"off": True}), 1, 412, "resource_exists"),
        ("add feed", ("feeds", "New", feed_body()), 1, 409, "name_taken"),
    ],
)
def test_a_write_is_checked_again_when_the_deploy_repo_moves(
    api, app, monkeypatch, ask, other, times, status, code
):
    add_feed(api)
    add_items(app, "core", {"id": "one", "labels": {"level": "high"}})
    gc = app.state.gitcrud
    feed, (cls, name, doc) = api.get(f"{FEEDS}/core"), other
    asks = {
        "remove feed": ("DELETE", f"{FEEDS}/core", None),
        "add group": ("PUT", f"{GROUPS}/new", _group_body()),
        "add choice": ("PUT", f"{FEEDS}/core/items/one/choice", {"edit": "mine"}),
        "add feed": ("PUT", f"{FEEDS}/new", feed_body()),
    }
    method, path, body = asks[ask]
    count = itertools.count()

    def change() -> None:
        if doc is None:
            gc.delete(cls, name, "other")
        elif times > 1:
            gc.put(cls, name, {**doc, "location": f"https://a.test/{next(count)}"}, "other")
        elif cls == "catalogue":
            gc.put(cls, name, {"id": "late", "body": "b", "path": "b.yaml", **doc}, "other")
        else:
            gc.put(cls, name, doc, "other")

    write_meanwhile(monkeypatch, gc, "put_many", change, times=times)
    headers = {"If-Match": feed.headers["ETag"]} if method == "DELETE" else NEW

    answer = api.request(method, path, json=body, headers=headers)

    assert (answer.status_code, answer.json().get("code")) == (status, code), answer.text
    if ask == "remove feed":
        assert ("core" in gc.list("feeds")) is (status != 200)
        assert not [held for held in gc.list("catalogue") if status == 200]


def test_a_create_already_in_review_is_a_conflict(api, app, remote):
    app.state.settings.env = "production"
    app.state.settings.gitops.mode = "team"
    app.state.forge = _Forge()

    first = put(api, f"{FEEDS}/core", feed_body())
    again = put(api, f"{FEEDS}/core", feed_body(enabled=False))

    assert (first.status_code, again.status_code) == (202, 409)
    assert again.json()["code"] == "name_taken"
    assert first.json()["review_branch"] in again.json()["detail"]


def test_a_caller_bound_to_an_org_sees_only_what_names_it(api, app):
    add_feed(api)
    add_items(app, "core", {"id": "one", "labels": {"level": "high"}}, {"id": "two"})
    add_group(api, "both", orgs=["org_a", "org_b"])
    add_group(api, "theirs", orgs=["org_b"], match={}, include=[])
    _org_admin(api, app, "org_a")

    groups = api.get(GROUPS).json()["items"]
    items = api.get(f"{FEEDS}/core/items").json()["items"]

    assert [(row["name"], row["group"]["orgs"]) for row in groups] == [("both", ["org_a"])]
    assert [row["id"] for row in items] == ["one"]
    assert api.get(f"{GROUPS}/theirs").status_code == 404
    assert api.get(FEEDS).status_code == 403
    assert put(api, f"{GROUPS}/mine", {"feed": "core", "orgs": ["org_a"]}).status_code == 403


def test_a_caller_bound_to_an_org_reads_the_choices_and_etags_of_its_own(api, app):
    add_feed(api)
    labels = {"level": "high"}
    held = [{"id": item, "labels": labels} for item in ("one", "theirs")]
    add_items(app, "core", *held, {"id": "unasked"})
    add_group(api, "both", orgs=["org_a", "org_b"])
    limits = {"theirs": ["org_b"], "one": ["org_a", "org_b"], "unasked": ["org_a"]}
    for item, orgs in limits.items():
        body = {"sources": {"main": {org: {"limit": 5} for org in orgs}}}
        made = put(api, f"{FEEDS}/core/items/{item}/choice", body)
        assert made.status_code == 200, made.text
    paths = {item: f"{FEEDS}/core/items/{item}/choice" for item in limits}
    whole = [api.get(path) for path in (paths["one"], f"{GROUPS}/both")]
    _org_admin(api, app, "org_a")

    own = [api.get(path) for path in (paths["one"], f"{GROUPS}/both")]

    assert ["ETag" in read.headers for read in whole + own] == [True, True, False, False]
    assert list(own[0].json()["choice"]["sources"]["main"]) == ["org_a"]
    assert [api.get(paths[item]).status_code for item in ("theirs", "unasked")] == [404, 404]


@pytest.mark.parametrize(
    ("file", "path"),
    [
        ("feeds/core", f"{FEEDS}/core/items"),
        ("feeds/core", "/api/v1/rule-decisions"),
        ("rule_groups/secret", f"{GROUPS}/secret"),
        ("rule_groups/secret", "/api/v1/rule-decisions"),
        ("catalogue/core/one", f"{FEEDS}/core/items/one"),
        ("rule_choices/core/one", f"{FEEDS}/core/items/one/choice"),
        ("orgs/org_b", "/api/v1/rule-decisions"),
    ],
)
def test_a_file_that_cannot_be_read_is_named_to_a_reader_of_every_org(
    api, app, api_settings, file, path
):
    add_feed(api)
    add_items(app, "core", {"id": "one", "labels": {"level": "high"}})
    add_group(api)
    cls, _, name = file.partition("/")
    if cls == "orgs":
        Path(api_settings.config_dir, "orgs", f"{name}.yaml").write_text("[", encoding="utf-8")
    else:
        app.state.gitcrud.repo.publish({f"config/{file}.yaml": "[not: valid"}, "cfg: damage")

    named = api.get(path)
    _org_admin(api, app, "org_a")
    unnamed = api.get(path)

    codes = [(read.status_code, read.json()["code"]) for read in (named, unnamed)]
    assert codes == [(409, "file_unreadable")] * 2
    assert name in named.json()["detail"]
    assert name not in unnamed.json()["detail"]


def _synced(api: TestClient, app, name: str, **query: Any) -> dict[str, Any]:
    """What a sync that worked answers."""
    return _sync_operation(api, app, name, **query)["response"]


def _sync_operation(api: TestClient, app, name: str, **query: Any) -> dict[str, Any]:
    """Ask for a sync and wait for its operation, on a lease this process holds."""
    deps = app.state.feed_fetcher._deps
    app.state.feed_fetcher._deps = lambda: replace(deps(), lease=lambda _: nullcontext(Held()))
    try:
        accepted = api.post(f"{FEEDS}/{name}/sync", params=query)
        assert accepted.status_code == 202, accepted.text
        for _ in range(200):
            found = api.get(accepted.headers["Location"]).json()
            if found["done"]:
                return found
            time.sleep(0.05)
        pytest.fail("the sync never finished")
    finally:
        app.state.feed_fetcher._deps = deps


def test_a_sync_fetches_now_and_the_feed_says_what_came(api, app, api_settings, remote):
    source = Path(api_settings.config_dir) / "upstream"
    source.mkdir(parents=True)
    (source / "a.yaml").write_text(item_file({"id": "one"}), encoding="utf-8")
    add_feed(api, **{"from": "files", "location": "upstream"})

    preview = _synced(api, app, "core", dry_run=True)
    assert preview["state"] == "preview", preview["detail"]
    assert api.get(f"{FEEDS}/core").json()["last_fetch"] is None
    assert "config/catalogue/core/one.yaml" not in remote_files(remote, _PREFIXES)

    result = _synced(api, app, "core")

    assert result["state"] == "fetched", result["detail"]
    assert "config/catalogue/core/one.yaml" in remote_files(remote, _PREFIXES)
    found = api.get(f"{FEEDS}/core").json()
    assert (found["last_fetch"]["state"], found["revision"]) == ("fetched", result["revision"])
    assert [row["id"] for row in api.get(f"{FEEDS}/core/items").json()["items"]] == ["one"]


def test_a_page_of_feeds_asks_the_remote_for_its_branches_once(api, app, api_settings, monkeypatch):
    source = Path(api_settings.config_dir) / "upstream"
    source.mkdir(parents=True)
    (source / "a.yaml").write_text(item_file({"id": "one"}), encoding="utf-8")
    names = ["closed", "other"]
    for name in names:
        add_feed(api, name, **{"from": "files", "location": "upstream"})
    app.state.settings.env = "production"
    app.state.settings.gitops.mode = "team"
    app.state.forge = _Forge()
    branches = {name: _synced(api, app, name)["branch"] for name in names}
    app.state.forge.shut = {branches["closed"]}
    repo = app.state.gitcrud.repo
    listings: list[int] = []
    listed = repo.listed_branch_heads
    monkeypatch.setattr(repo, "listed_branch_heads", lambda: listings.append(1) or listed())
    monkeypatch.setattr(repo, "_fetch_refs", lambda **_: pytest.fail("a read fetched"))

    rows = api.get(FEEDS).json()["items"]

    shown = {row["name"]: row["waiting_branch"] for row in rows}
    assert shown == {"closed": None, "other": branches["other"]}
    assert len(listings) == 1


@pytest.mark.parametrize("busy", [False, True], ids=["runs_the_pass", "another_runs_it"])
def test_a_pass_fetches_a_review_another_replica_opened(
    api, app, api_settings, remote, tmp_path, busy: bool
):
    add_feed(api)
    app.state.settings.env = "production"
    app.state.settings.gitops.mode = "team"
    app.state.forge = _Forge()
    other = GitopsRepo(
        local_path=str(tmp_path / "other"),
        repo_url=str(remote),
        branch=api_settings.gitops.branch,
        push=True,
    )
    other.ensure()
    catalogue = app.state.gitcrud.resource_class("catalogue")
    review = pr_branch_name("rule_groups", "catalogue/core/_fetch", "1")
    path = f"{catalogue.directory}/core/one.yaml"
    other.publish({path: "title: one\n"}, "r", branch=review)

    def shown() -> str | None:
        return api.get(FEEDS).json()["items"][0]["waiting_branch"]

    before = shown()
    pass_now(app, busy=busy)

    assert (before, shown()) == (None, review)
    remote.rename(tmp_path / "gone.git")
    assert pass_now(app, busy=busy).state is not PassState.STOPPED


def test_a_feed_that_is_off_or_missing_is_not_synced(api):
    add_feed(api, enabled=False)

    off = api.post(f"{FEEDS}/core/sync")

    assert (off.status_code, off.json()["code"]) == (409, "feed_off")
    assert api.post(f"{FEEDS}/nope/sync").status_code == 404


def _org_admin(api: TestClient, app, org: str) -> None:
    """Sign the client in as an admin of *org* alone."""
    groups_store = app.state.group_store
    ensure_org_role_groups(group_store=groups_store, org=org)
    [admins] = [name for name, role in org_role_groups(org=org).items() if role == "org_admin"]
    app.state.account_store.create("ann", "ann-password-9x", org=org, groups=[admins])
    groups_store.add_member(admins, "ann")
    signed_in = api.post(
        "/api/v1/auth/login", json={"username": "ann", "password": "ann-password-9x"}
    )
    assert signed_in.status_code == 200, signed_in.text
    api.headers["Authorization"] = f"Bearer {signed_in.json()['access_token']}"


def add_source(api: TestClient, api_settings, sample_source: dict) -> None:
    """Add a source with a table of its own, which a made-up item can bind to."""
    meta = Path(api_settings.schemas.schemas_dir) / "meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "events.yaml").write_text(
        "columns:\n  - {name: event_name, type: string}\n", encoding="utf-8"
    )
    schema = {"meta_schema": "meta/events", "meta_schema_version": "1.0.0"}
    body = {**sample_source, "schema_config": {"engine": "MergeTree", **schema}}
    created = api.post("/api/v1/sources", json=body)
    assert created.status_code in (200, 201), created.text


@pytest.fixture
def generated(api, app, api_settings, sample_source) -> tuple[str, str]:
    """A feed and a group added by API, fetched and passed: the hunt and rule they made."""
    add_source(api, api_settings, sample_source)
    upstream = Path(api_settings.config_dir) / "upstream"
    upstream.mkdir(parents=True)
    wanted = {"id": "one", "title": "The one", "wants": "x", "labels": {"level": "high"}}
    (upstream / "a.yaml").write_text(item_file(wanted), encoding="utf-8")
    add_feed(api, **{"from": "files", "location": "upstream", "trial": {"days": 0}})
    add_group(api)
    _synced(api, app, "core")
    result = pass_now(app)
    assert result.state is PassState.DONE, result.detail
    [rule] = app.state.gitcrud.list("rules")
    return "feeds_test-source", rule


def test_a_held_fetch_names_each_rule_it_would_stop_with_its_title(
    api, app, api_settings, generated
):
    _, rule = generated
    app.state.settings.feeds.large_removal_rules = 0
    (Path(api_settings.config_dir) / "upstream" / "a.yaml").write_text("items: []\n")

    result = _synced(api, app, "core")

    fetched = api.get(f"{FEEDS}/core").json()["last_fetch"]
    [listed] = api.get(FEEDS).json()["items"]
    for said in (result, fetched, listed["last_fetch"]):
        found = (said["state"], said["stops"], said["stops_titles"])
        assert found == ("held", [rule], {rule: "The one"})
    _org_admin(api, app, "org_a")
    assert api.get(f"{FEEDS}/core").status_code == 403


_SIGMA_RULE = """\
title: Encoded command
id: 0a1b2c3d-0000-4000-8000-000000000001
status: test
level: high
author: Jo Ruse
tags: [attack.execution]
logsource:
    product: windows
detection:
    sel:
        CommandLine|contains: whoami
    condition: sel
"""


def test_a_feed_and_a_group_added_by_api_become_a_hunt_the_runner_loads(
    api, app, api_settings, sample_source, remote
):
    app.state.feed_types = {SIGMA: app.state.sigma_type}
    views = [{"standard": "sigma", "taxonomy": "windows"}]
    add_source(api, api_settings, {**sample_source, "views": views})
    upstream = Path(api_settings.config_dir) / "upstream"
    upstream.mkdir(parents=True)
    (upstream / "a.yml").write_text(_SIGMA_RULE, encoding="utf-8")
    files = {"type": SIGMA, "from": "files", "location": "upstream"}
    add_feed(api, **files, trial={"days": 0})
    add_group(api, orgs=["org_a", "org_b"])
    _synced(api, app, "core")

    result = pass_now(app)

    assert result.state is PassState.DONE, result.detail
    assert api.get("/api/v1/rule-decisions").json()["items"] == []
    [rule] = app.state.gitcrud.list("rules")
    hunt = "feeds_test-source"
    written = remote_files(remote, ("config/rules/", "config/hunts/"))
    assert written == {f"config/hunts/{hunt}.yaml", f"config/rules/{rule}.yaml"}
    clone = app.state.gitcrud.repo_path / "config"
    spec = load_specs(clone / "hunts", rules_dir=clone / "rules", default_target="dfe.detections")[
        hunt
    ]
    assert (spec.missed_rules, spec.skipped_rules, spec.unresolved_customers) == ({}, {}, [])
    [batch] = spec.batches
    [loaded] = batch.rules.values()
    assert batch.source[1] == "test-source"
    assert (spec.customers, len(batch.tenant_ids)) == (["org_a", "org_b"], 2)
    assert (loaded.rule_id, loaded.name) == (rule, "Encoded command")
    assert (loaded.author, list(loaded.tags)) == ("Jo Ruse", ["attack.execution"])


def test_a_saved_field_map_changes_what_waits_at_once(api, app, api_settings, sample_source):
    app.state.feed_types = {SIGMA: app.state.sigma_type}
    views = [{"standard": "sigma", "taxonomy": "windows"}]
    add_source(api, api_settings, {**sample_source, "views": views})
    upstream = Path(api_settings.config_dir) / "upstream"
    upstream.mkdir(parents=True)
    (upstream / "a.yml").write_text(_SIGMA_RULE, encoding="utf-8")
    files = {"type": SIGMA, "from": "files", "location": "upstream"}
    add_feed(api, **files, trial={"days": 0})
    add_group(api, orgs=["org_a"])
    _synced(api, app, "core")
    assert pass_now(app).state is PassState.DONE
    assert api.get("/api/v1/rule-decisions").json()["items"] == []

    # Renames for another product alone, so the standard no longer covers windows.
    steps = {"linux": [{"fields": {"Image": "process_path"}}]}
    saved = api.post("/api/v1/field-maps", json={"standard": "ecs", "sigma": steps})

    assert saved.status_code == 201, saved.text
    # One for the source's running rule, one for the item no source takes.
    rows = api.get("/api/v1/rule-decisions").json()["items"]
    assert [(row["state"], row["source"]) for row in rows] == [
        ("waiting", "test-source"),
        ("waiting", ""),
    ]


def _hunt_body(api: TestClient, hunt: str, **changes: Any) -> dict[str, Any]:
    read = api.get(f"/api/v1/hunts/{hunt}")
    assert read.status_code == 200, read.text
    found = read.json()
    body = {
        "cron": found["cron"],
        "customers": found["customers"],
        "rules": [entry["rule_name"] for entry in found["rules"]],
    }
    return {**body, **changes}


def test_a_person_sets_the_cron_and_enabled_of_a_generated_hunt(api, app, generated):
    hunt, _ = generated

    changed = api.put(
        f"/api/v1/hunts/{hunt}", json=_hunt_body(api, hunt, cron="0 * * * *", enabled=False)
    )
    app.state.gitcrud.put_many([("rule_groups", "windows", {"feed": "core"})], "t", "cfg: none")
    pass_now(app)

    assert changed.status_code == 200, changed.text
    stored = app.state.gitcrud.get("hunts", hunt)
    assert (stored["cron"], stored["enabled"], stored["rules"]) == ("0 * * * *", False, [])

    idle = api.put(f"/api/v1/hunts/{hunt}", json=_hunt_body(api, hunt, cron="5m"))

    assert idle.status_code == 200, idle.text
    assert app.state.gitcrud.get("hunts", hunt) == {**stored, "cron": "5m"}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        pytest.param({"rules": ["mine"]}, "generated_hunt", id="rules"),
        pytest.param({"customers": ["org_b"]}, "generated_hunt", id="customers"),
        pytest.param({"log_buffer": 5}, "generated_hunt", id="log_buffer"),
        pytest.param({"display_name": "Mine"}, "generated_hunt", id="display_name"),
        pytest.param({"cron": "nonsense"}, "validation_error", id="cron"),
    ],
)
def test_nothing_else_of_a_generated_hunt_changes(api, app, generated, changes, code):
    hunt, _ = generated
    before = app.state.gitcrud.get("hunts", hunt)

    response = api.put(f"/api/v1/hunts/{hunt}", json=_hunt_body(api, hunt, **changes))

    assert (response.status_code, response.json()["code"]) == (422, code), response.text
    assert app.state.gitcrud.get("hunts", hunt) == before


def test_a_generated_hunt_and_rule_are_the_engines(api, app, generated):
    hunt, rule = generated
    mine = {
        "name": "mine",
        "cron": "*/5 * * * *",
        "customers": ["org_a"],
        "rules": [rule],
        "global_source_table_name": app.state.gitcrud.get("hunts", hunt)[
            "global_source_table_name"
        ],
    }
    edit = {"severity": "low", "where_clause": "1 = 1"}

    refused = [
        api.delete(f"/api/v1/hunts/{hunt}"),
        api.post("/api/v1/hunts", json=mine),
        api.put(f"/api/v1/rules/{rule}", json=edit),
        api.put(f"/api/v1/rules-v2/{rule}", json=edit),
        api.delete(f"/api/v1/rules/{rule}"),
        api.delete(f"/api/v1/rules-v2/{rule}"),
    ]

    assert [(r.status_code, r.json()["code"]) for r in refused] == [
        (409, "generated_hunt"),
        (422, "generated_rule"),
        (409, "generated_rule"),
        (409, "generated_rule"),
        (409, "generated_rule"),
        (409, "generated_rule"),
    ]
    assert app.state.gitcrud.get("rules", rule)["origin"]["feed"] == "core"


@pytest.mark.parametrize("version", ["rules", "rules-v2"])
def test_a_rule_whose_file_cannot_be_read_is_deleted_but_not_edited(api, app, version):
    gc = app.state.gitcrud
    gc.repo.publish({"config/rules/damaged.yaml": "[not: valid"}, "cfg: damage")
    path = f"/api/v1/{version}/damaged"

    edited = api.put(path, json={"severity": "low", "where_clause": "a = 1"})
    deleted = api.delete(path)

    assert (edited.status_code, edited.json()["code"]) == (409, "file_unreadable")
    assert deleted.is_success, deleted.text
    assert "damaged" not in gc.list("rules")
    assert api.delete(path).status_code == 404


@pytest.mark.parametrize("version", ["rules", "rules-v2"])
def test_a_rule_a_feed_takes_while_it_is_deleted_is_a_conflict(api, app, monkeypatch, version):
    gc = app.state.gitcrud
    made = api.post(
        "/api/v1/rules",
        json={
            "name": "mine",
            "severity": "low",
            "user_sql": "SELECT * FROM dfe.main WHERE severity = 'high'",
            "source": "main",
        },
    )
    assert made.status_code == 201, made.text
    name = made.json()["rule"]["name"]
    origin = {"feed": "core", "item": "one", "source": "test_source"}
    taken = {**gc.get("rules", name), "origin": origin}
    write_meanwhile(monkeypatch, gc, "delete", lambda: gc.put("rules", name, taken, "other"))

    answer = api.delete(f"/api/v1/{version}/{name}")

    assert (answer.status_code, answer.json()["code"]) == (409, "conflict"), answer.text
    assert gc.get("rules", name)["origin"] == origin


def test_what_waits_is_listed_and_counted_to_each_org_for_itself(
    api, app, api_settings, sample_source
):
    add_source(api, api_settings, sample_source)
    add_feed(api, trial={"days": 1})
    high = {"level": "high", "labels": {"level": "high"}}
    add_items(
        app,
        "core",
        {"id": "one", "body": "wants: x", **high},
        {"id": "two", "body": "reads: [nowhere]", **high},
        {"id": "low", "body": "reads: [nowhere]"},
    )
    assert api.post("/api/v1/orgs", json={"name": "org_c"}).status_code == 201
    add_group(api, orgs=["org_a", "org_b", "org_c"])
    add_group(api, "theirs", orgs=["org_b"], match={}, include=["low"])
    counter = Counter()
    counter.ready_tenants = {"org_a", "org_b"}
    counter.matches = {("x", "org_a"): 500, ("x", "org_b"): 600}
    app.state.rule_trials = counter
    assert pass_now(app).state is PassState.DONE

    def rows() -> list[tuple[str, str, str, int | None]]:
        read = api.get("/api/v1/rule-decisions").json()
        [first] = api.get("/api/v1/rule-decisions", params={"page_size": 1}).json()["items"]
        assert first == read["items"][0]
        for page_size in (1, 50):
            page = api.get("/api/v1/rule-decisions", params={"page_size": page_size}).json()
            assert page["total_size"] == len(read["items"])
        return sorted((r["item"], r["org"], r["state"], r["matches"]) for r in read["items"])

    both = [("one", "org_a", "noisy", 500), ("one", "org_b", "noisy", 600)]
    assert rows() == [
        ("low", "", "waiting", None),
        *both,
        ("one", "org_c", "waiting", None),
        ("two", "", "waiting", None),
    ]
    refused = api.get("/api/v1/rule-decisions", params={"filter": 'state = "noisy"'})
    assert (refused.status_code, refused.json()["code"]) == (400, "unsupported_parameter")
    _org_admin(api, app, "org_a")
    assert rows() == [both[0], ("two", "", "waiting", None)]
    own = api.get("/api/v1/rule-decisions").json()["items"][0]
    assert (own["title"], own["level"], own["limit"]) == ("one", "high", 100)


@pytest.mark.parametrize(
    "another", [True, False], ids=["another_works_them_out", "this_read_works_them_out"]
)
def test_what_waits_says_the_rules_are_loading_while_they_are_worked_out(
    api, app, api_settings, sample_source, another: bool
):
    add_source(api, api_settings, sample_source)
    add_feed(api)
    add_items(app, "core", {"id": "one", "level": "high", "labels": {"level": "high"}})
    add_group(api)
    inside, let_go = threading.Event(), threading.Event()
    counter = Counter()
    counter.on_ready = lambda: (inside.set(), let_go.wait(60))
    app.state.rule_trials = counter
    app.state.settings.feeds.read_wait_seconds = 0

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            if another:
                running = pool.submit(app.state.rule_pass.decisions)
                assert inside.wait(60)
            refused = api.get("/api/v1/rule-decisions")
            assert inside.wait(60)
        finally:
            let_go.set()
        if another:
            with pytest.raises(FeedsLoadingError):
                running.result(60)

    said = refused.json()
    assert (refused.status_code, said["code"]) == (503, "feeds_loading"), refused.text
    assert refused.headers["Retry-After"] == "30"
    assert said["detail"] == "The rules are still loading after a restart"
    app.state.settings.feeds.read_wait_seconds = 60
    later = api.get("/api/v1/rule-decisions")
    app.state.rule_pass.forget()
    afresh = api.get("/api/v1/rule-decisions")
    assert (later.status_code, afresh.status_code) == (200, 200), later.text
    assert later.json()["items"] == afresh.json()["items"] != []


@contextmanager
def _tree_held(app):
    """Hold the deploy repo's tree, so a work-out can't read it until the block ends."""
    held, let_go = threading.Event(), threading.Event()

    def hold() -> None:
        with app.state.gitcrud.reading():
            held.set()
            let_go.wait(60)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holding = pool.submit(hold)
        try:
            assert held.wait(60)
            yield
        finally:
            let_go.set()
        holding.result(60)


def _join_work_outs() -> None:
    for thread in threading.enumerate():
        if thread.name == "feeds-read":
            thread.join(60)
            assert not thread.is_alive()


def test_a_work_out_that_fails_after_its_reader_left_is_done_again(api, app):
    add_feed(api)
    app.state.gitcrud.repo.publish({"config/feeds/core.yaml": "[not: valid"}, "cfg: damage")
    app.state.settings.feeds.read_wait_seconds = 0

    with _tree_held(app):
        gave_up = api.get("/api/v1/rule-decisions")
    _join_work_outs()
    with _tree_held(app):
        afresh = api.get("/api/v1/rule-decisions")
    _join_work_outs()
    app.state.settings.feeds.read_wait_seconds = 60
    told = api.get("/api/v1/rule-decisions")

    codes = [(read.status_code, read.json()["code"]) for read in (gave_up, afresh, told)]
    loading = (503, "feeds_loading")
    assert codes == [loading, loading, (409, "file_unreadable")]
    assert "core" in told.json()["detail"]


_RUNNING_B = [("org_a", "noisy", 500, 100), ("org_b", "running", 600, 600)]


def test_a_group_and_an_item_say_what_runs_for_the_orgs_a_caller_sees(
    api, app, api_settings, sample_source
):
    add_source(api, api_settings, sample_source)
    add_feed(api, trial={"days": 1})
    high = {"labels": {"level": "high"}}
    add_items(
        app,
        "core",
        {"id": "one", "body": "wants: x", **high},
        {"id": "two", "body": "reads: [nowhere]", **high},
        {"id": "low", "body": "wants: x", "labels": {"level": "low"}},
    )
    add_group(api, orgs=["org_a", "org_b"])
    accepted = {"sources": {"test-source": {"org_b": {"limit": 600}}}}
    assert put(api, f"{FEEDS}/core/items/one/choice", accepted).status_code == 200
    counter = Counter()
    counter.ready_tenants = {"org_a", "org_b"}
    counter.matches = {("x", "org_a"): 500, ("x", "org_b"): 600}
    app.state.rule_trials = counter
    app.state.settings.feeds.count_wait_seconds = 60

    def counts() -> dict[str, int]:
        [listed] = api.get("/api/v1/rule-groups").json()["items"]
        assert api.get("/api/v1/rule-groups/windows").json()["counts"] == listed["counts"]
        return listed["counts"]

    def runs() -> list[tuple[str, str, int, int]]:
        found = api.get("/api/v1/feeds/core/items/one").json()["runs"]
        assert {run["source"] for run in found} <= {"test-source"}
        return [(run["org"], run["state"], run["matches"], run["limit"]) for run in found]

    untried = {"items": 2, "running": 0, "held": 0, "idle": 2, "to_decide": 0}
    assert (counts(), runs()) == (untried, [])
    assert pass_now(app).state is PassState.DONE

    tried = {"items": 2, "running": 1, "held": 0, "idle": 1, "to_decide": 1}
    assert (counts(), runs()) == (tried, _RUNNING_B)
    gc = app.state.gitcrud
    hunt = gc.get("hunts", "feeds_test-source")
    for stops in ({"enabled": False}, {"customer_tenant_ids": {"org_b": ["org_b"]}}):
        gc.put("hunts", "feeds_test-source", hunt | stops, "test")
        assert counts() == {**tried, "running": 0, "held": 1}
        assert runs()[1][:2] == ("org_b", "paused")
    gc.put("hunts", "feeds_test-source", hunt, "test")
    _org_admin(api, app, "org_a")
    assert counts() == {**tried, "running": 0, "held": 1}
    assert runs() == _RUNNING_B[:1]


def _limits(**limits: int) -> dict[str, Any]:
    return {"sources": {"test-source": {org: {"limit": at} for org, at in limits.items()}}}


_TO_DECIDE = {"noisy", "unmeasured", "version_waiting", "name_taken"}
_NOISY_A = {("x", "org_a"): 500}
_MINE = ("rule", "name: mine\n")


def _choice_now(**use: Any) -> dict[str, Any]:
    return {"sources": {"test-source": {"org_a": use}}}


@pytest.mark.parametrize(
    ("matches", "fails", "then", "decide"),
    [
        pytest.param({}, {}, [], (0, 0), id="runs_for_both"),
        pytest.param(_NOISY_A, {}, [], (1, 1), id="noisy_for_the_caller"),
        pytest.param({("x", "org_b"): 500}, {}, [], (1, 0), id="noisy_for_another"),
        pytest.param({**_NOISY_A, ("x", "org_b"): 600}, {}, [], (1, 1), id="noisy_for_both"),
        pytest.param({}, {("x", "org_b"): "too slow"}, [], (1, 0), id="not_measured"),
        pytest.param(
            {}, {("x", "org_a"): "too slow"}, [("day", 1)], (0, 0), id="not_measured_the_day_before"
        ),
        pytest.param(
            {("y", "org_b"): 500},
            {},
            [("body", "wants: y"), ("pass", None)],
            (1, 0),
            id="newer_version_noisy",
        ),
        pytest.param(
            {},
            {("y", "org_a"): "too slow"},
            [("body", "wants: y"), ("pass", None)],
            (1, 1),
            id="newer_version_not_measured",
        ),
        pytest.param({}, {}, [_MINE], (1, 1), id="a_person_s_rule_has_the_name"),
        pytest.param({}, {}, [("rule", "[broken\n")], (1, 1), id="its_file_cannot_be_read"),
        pytest.param(
            {}, {}, [_MINE, ("hunt", "[broken\n")], (0, 0), id="named_but_the_hunt_is_broken"
        ),
        pytest.param({}, {}, [_MINE, ("schema", "[broken\n")], (0, 0), id="named_but_no_table"),
        pytest.param({}, {}, [_MINE, ("disabled", None)], (0, 0), id="named_but_disabled"),
        pytest.param(_NOISY_A, {}, [("disabled", None)], (0, 0), id="noisy_but_disabled"),
        pytest.param(_NOISY_A, {}, [("choice", _limits(org_a=500))], (0, 0), id="limit_raised"),
        pytest.param(
            {("x", "org_a"): 90, ("x", "org_b"): 500},
            {},
            [("choice", _limits(org_a=50, org_b=500))],
            (0, 0),
            id="limit_raised_for_another",
        ),
        pytest.param(
            {**_NOISY_A, ("x", "org_b"): 500},
            {},
            [("choice", {"edit": "wants: y"})],
            (0, 0),
            id="noisy_text_edited",
        ),
        pytest.param(_NOISY_A, {}, [("choice", _choice_now(stop=True))], (0, 0), id="stopped"),
        pytest.param(
            _NOISY_A,
            {},
            [("choice", _choice_now(stop=True)), ("pass", None), ("choice", _limits(org_b=100))],
            (1, 1),
            id="stop_taken_back",
        ),
        pytest.param(_NOISY_A, {}, [("choice", {"off": True})], (0, 0), id="off"),
    ],
)
def test_a_group_counts_the_rules_one_of_its_orgs_has_to_decide_on(
    api, app, api_settings, sample_source, matches, fails, then, decide
):
    add_source(api, api_settings, sample_source)
    add_feed(api, trial={"days": 1})
    item = {"id": "one", "body": "wants: x", "labels": {"level": "high"}}
    waits = {"id": "two", "body": "reads: [nowhere]", "labels": {"level": "high"}}
    add_items(app, "core", item, waits)
    add_group(api, orgs=["org_a", "org_b"])
    counter = Counter()
    counter.ready_tenants = {"org_a", "org_b"}
    counter.matches, counter.fails = matches, fails
    app.state.rule_trials = counter
    app.state.settings.feeds.count_wait_seconds = 60
    assert pass_now(app).state is PassState.DONE

    def later(days: int) -> None:
        deps = app.state.rule_pass._deps
        day = datetime.now(UTC).date() + timedelta(days=days)
        app.state.rule_pass._deps = lambda: replace(deps(), today=lambda: day)

    def choose(choice: dict[str, Any]) -> None:
        path = f"{FEEDS}/core/items/one/choice"
        made = put(api, path, choice, etag=api.get(path).headers.get("ETag"))
        assert made.status_code == 200, made.text

    def pass_again(_: object) -> None:
        assert pass_now(app).state is PassState.DONE

    schema = Path(api_settings.schemas.schemas_dir) / "meta" / "events.yaml"
    steps = {
        "body": lambda body: add_items(app, "core", {**item, "body": body}),
        "pass": pass_again,
        "rule": lambda text: _write(app, f"rules/{rule_name('test-source', 'core', 'one')}", text),
        "hunt": lambda text: _write(app, "hunts/feeds_test-source", text),
        "schema": lambda text: schema.write_text(text, encoding="utf-8"),
        "disabled": lambda _: api.patch("/api/v1/sources/test-source", json={"enabled": False}),
        "choice": choose,
        "day": later,
    }
    for step, given in then:
        steps[step](given)

    def to_decide() -> int:
        [group] = api.get(GROUPS).json()["items"]
        assert api.get(f"{GROUPS}/windows").json()["counts"] == group["counts"]
        listed = api.get("/api/v1/rule-decisions").json()["items"]
        waiting = {row["item"] for row in listed if row["state"] in _TO_DECIDE}
        assert group["counts"]["to_decide"] == len(waiting)
        return len(waiting)

    every = to_decide()
    _org_admin(api, app, "org_a")
    assert (every, to_decide()) == decide


def test_a_group_has_no_count_to_decide_on_until_the_rules_are_worked_out(
    api, app, api_settings, sample_source
):
    add_source(api, api_settings, sample_source)
    add_feed(api)
    add_items(app, "core", {"id": "one", "body": "wants: x", "labels": {"level": "high"}})
    add_group(api)
    counter = Counter()
    let_go = threading.Event()
    counter.on_ready = lambda: let_go.wait(60)
    app.state.rule_trials = counter
    app.state.settings.feeds.count_wait_seconds = 0
    app.state.settings.feeds.read_wait_seconds = 30

    def to_decide() -> list[int | None]:
        [group] = api.get(GROUPS).json()["items"]
        rows = [group, api.get(f"{GROUPS}/windows").json()]
        assert [row["counts"]["items"] for row in rows] == [1, 1]
        return [row["counts"]["to_decide"] for row in rows]

    try:
        started = time.monotonic()
        assert to_decide() == [None, None]
        # A count read gives up after its own wait, not after a decisions read's.
        assert time.monotonic() - started < 20
    finally:
        let_go.set()
    _join_work_outs()
    app.state.settings.feeds.count_wait_seconds = 60
    assert to_decide() == [0, 0]

    app.state.gitcrud.repo.publish({"config/feeds/bad.yaml": "[not: valid"}, "cfg: damage")
    assert to_decide() == [None, None]
    told = api.get("/api/v1/rule-decisions")
    assert (told.status_code, told.json()["code"]) == (409, "file_unreadable")
    app.state.gitcrud.repo.publish({}, "cfg: repair", ["config/feeds/bad.yaml"])
    assert to_decide() == [0, 0]


def test_a_source_no_rule_is_written_for_is_named_in_the_feed(api, sample_source):
    add_feed(api)
    created = api.post("/api/v1/sources", json=sample_source)
    assert created.status_code in (200, 201), created.text

    one = api.get(f"{FEEDS}/core").json()["sources_without_rules"]
    [listed] = api.get(FEEDS).json()["items"]

    assert "no schema" in one["test-source"]
    assert listed["sources_without_rules"] == one


@pytest.mark.parametrize(
    ("others", "left", "unusable"),
    [
        pytest.param([], None, (), id="the_hunt_s_only_org"),
        pytest.param(["org_b"], ["org_b"], (), id="one_of_two"),
        pytest.param([], None, ("hunts/feeds_a b", "rules/a rule"), id="beside_unusable_names"),
    ],
)
def test_a_deleted_org_leaves_every_group_choice_and_generated_hunt(
    api, app, generated, others, left, unusable
):
    hunt, rule = generated
    if others:
        add_group(api, "more", orgs=["org_a", *others])
    chosen = {"sources": {"test-source": {"org_a": {"limit": 5}}}}
    assert put(api, f"{FEEDS}/core/items/one/choice", chosen).status_code == 200
    pass_now(app)
    gc = app.state.gitcrud
    figures = {"counts": {"org_a": 4210, "org_b": 5}, "was": {"org_a": 1}}
    waiting = {"bound_condition": {"form": NAME, "wants": "y"}, "tried": "2026-01-01", **figures}
    gc.put("rules", rule, {**gc.get("rules", rule), "next": waiting}, "test")
    for name in unusable:
        _write(app, name, "customers: [org_a]\n")

    gone = api.delete("/api/v1/orgs/org_a")

    assert gone.status_code in (200, 202, 204), gone.text
    kept = [(gc.repo_path / "config" / f"{name}.yaml").read_text() for name in unusable]
    assert kept == ["customers: [org_a]\n"] * len(unusable)
    assert gc.get("rules", rule)["next"] == {**waiting, "counts": {"org_b": 5}, "was": {}}
    assert gc.get("rule_groups", "windows")["orgs"] == []
    assert gc.list("rule_choices") == []
    if left is None:
        assert [name for name in gc.list("hunts") if " " not in name] == []
    else:
        assert gc.get("rule_groups", "more")["orgs"] == left
        found = gc.get("hunts", hunt)
        assert found["customers"] == left
        assert list(found["customer_tenant_ids"]) == left
        assert [list(names) for names in found["org_lists"].values()] == [left]
    assert pass_now(app).state is PassState.DONE


def test_a_sync_whose_fetch_fails_is_a_failed_operation(api, app):
    add_feed(api, **{"from": "files", "location": "absent"})

    done = _sync_operation(api, app, "core")

    assert done["response"] is None, done
    detail = done["error"]["detail"]
    assert "there is no directory at the feed's location and subdir" in detail, done
    assert "absent" not in detail, done
    assert api.get(f"{FEEDS}/core").json()["last_fetch"]["state"] == "failed"


def test_the_spec_says_what_the_writes_answer_and_take(api, app):
    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    writes = [
        f"{FEEDS}/{{name}}",
        f"{GROUPS}/{{name}}",
        f"{FEEDS}/{{name}}/items/{{item}}/choice",
    ]

    for path in writes:
        for verb in ("put", "delete"):
            assert "202" in spec["paths"][path][verb]["responses"], (verb, path)
    assert schemas["RuleGroupWrite"]["properties"]["orgs"]["minItems"] == 1
    assert "orgs" in schemas["RuleGroupWrite"]["required"]
    assert len(schemas["RuleChoiceWrite"]["anyOf"]) == 3
    per_source = schemas["RuleChoiceWrite"]["properties"]["sources"]["additionalProperties"]
    assert "patternProperties" not in per_source
    assert per_source["propertyNames"]["pattern"]
    decisions = spec["paths"]["/api/v1/rule-decisions"]["get"]["responses"]
    assert "clickhouse_unreachable" in decisions["503"]["description"]
    assert (
        "file_unreadable"
        in spec["paths"][f"{FEEDS}/{{name}}"]["get"]["responses"]["409"]["description"]
    )


def test_a_list_names_what_it_cannot_read(api, app):
    add_feed(api)
    add_items(app, "core", {"id": "one", "labels": {"level": "high"}})
    add_group(api)
    damaged = ["feeds/bad", "catalogue/core/bad", "rule_groups/bad"]
    files = {f"config/{name}.yaml": "[not: valid" for name in damaged}
    app.state.gitcrud.repo.publish(files, "cfg: damage")
    asked = {"feed": "core", "include": ["bad", "absent"]}

    def unreachable(path: str) -> list[str]:
        return api.get(path).json()["unreachable"]

    preview = api.post(f"{GROUPS}/preview", json=asked).json()
    assert unreachable(FEEDS) == ["feeds/bad"]
    assert unreachable(f"{FEEDS}/core/items") == ["catalogue/core/bad", "rule_groups/bad"]
    assert unreachable(GROUPS) == ["rule_groups/bad"]
    assert (preview["unreachable"], preview["not_fetched"]) == (["catalogue/core/bad"], ["absent"])

    _org_admin(api, app, "org_a")
    assert unreachable(f"{FEEDS}/core/items") == unreachable(GROUPS) == []


@pytest.mark.parametrize(
    ("file", "page", "named"),
    [
        pytest.param("feeds/a feed", FEEDS, "feeds/a feed", id="feed"),
        pytest.param("rule_groups/a group", GROUPS, "rule_groups/a group", id="group"),
        pytest.param(
            "rule_choices/core/a choice",
            f"{FEEDS}/core/items",
            "rule_choices/core/a choice",
            id="choice",
        ),
        pytest.param(
            "catalogue/core/an item",
            f"{FEEDS}/core/items",
            "catalogue/core/an item",
            id="item",
        ),
        pytest.param(
            "catalogue/core/caf\udce9",
            f"{FEEDS}/core/items",
            "catalogue/core/caf\\xe9",
            id="item_not_utf8",
        ),
        pytest.param("rules/a rule", FEEDS, "rules/a rule", id="rule"),
        pytest.param("hunts/a hunt", FEEDS, "hunts/a hunt", id="hunt"),
    ],
)
def test_a_name_the_feeds_cannot_use_is_skipped_named_and_logged_once(
    api, app, api_settings, sample_source, file: str, page: str, named: str
):
    add_source(api, api_settings, sample_source)
    upstream = Path(api_settings.config_dir) / "upstream"
    upstream.mkdir(parents=True, exist_ok=True)
    (upstream / "a.yaml").write_text(item_file({"id": "one"}), encoding="utf-8")
    add_feed(api, **{"from": "files", "location": "upstream"})
    add_group(api)
    _write(app, file, "{}\n")
    # Another test in this process may have named the same file.
    log_skipped.cache_clear()
    logged: list[str] = []
    sink = logger.add(logged.append, level="WARNING")
    asked = {"feed": "core", "match": {"level": ["high"]}, "orgs": ["org_a"]}

    try:
        synced = _synced(api, app, "core")
        passed = pass_now(app)
        codes = [
            api.get(path).status_code
            for path in (FEEDS, f"{FEEDS}/core/items", GROUPS, "/api/v1/rule-decisions")
        ]
        codes.append(api.post(f"{GROUPS}/preview", json=asked).status_code)
        unreachable = api.get(page).json()["unreachable"]
    finally:
        logger.remove(sink)

    assert synced["state"] == "fetched", synced["detail"]
    assert (passed.state, codes) == (PassState.DONE, [200] * 5), passed.detail
    assert unreachable == [named]
    assert sum("Rule feeds skip a name" in line for line in logged) == 1


def test_a_review_branch_whose_name_is_not_utf8_is_named(api, app, api_settings, remote):
    source = Path(api_settings.config_dir) / "upstream"
    source.mkdir(parents=True)
    (source / "a.yaml").write_text(item_file({"id": "one"}), encoding="utf-8")
    add_feed(api, **{"from": "files", "location": "upstream"})
    app.state.settings.env = "production"
    app.state.settings.gitops.mode = "team"
    app.state.forge = _Forge()
    branch = _synced(api, app, "core")["branch"]
    under = branch.rpartition("/")[0]
    with Repo(str(remote)) as git:
        head = git.refs[Ref(f"refs/heads/{branch}".encode())]
        git.refs[Ref(f"refs/heads/{under}/caf".encode() + b"\xe9")] = head

    answer = api.get(FEEDS)

    assert answer.status_code == 200, answer.text
    assert answer.json()["unreachable"] == [f"{under}/caf\\xe9"]
    assert answer.json()["items"][0]["waiting_branch"] == branch
    assert _synced(api, app, "core")["state"] == "waiting"


def test_an_item_is_read_only_from_a_file_that_declares_it(api, app):
    add_feed(api)
    add_items(app, "core", {"id": "one"})
    app.state.gitcrud.put("catalogue", "core/one", {"id": "two", "body": "b", "path": "p"}, "t")

    answer = api.get(f"{FEEDS}/core/items/one")

    assert (answer.status_code, answer.json()["code"]) == (409, "file_unreadable"), answer.text


@pytest.mark.parametrize(
    ("stored", "status", "code"),
    [
        pytest.param("{}\n", 412, "resource_exists", id="an_empty_document_is_there"),
        pytest.param("[not: valid", 409, "file_unreadable", id="not_yaml"),
    ],
)
def test_a_create_over_a_stored_file_is_refused(api, app, stored, status, code):
    app.state.gitcrud.repo.publish({"config/feeds/held.yaml": stored}, "cfg: held")

    answer = put(api, f"{FEEDS}/held", feed_body())

    assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text


def _write(app, name: str, content: str | Path | None) -> None:
    """Set one file of the deploy repo's tree: its text, a link to a path, or nothing."""
    file = app.state.gitcrud.repo_path / "config" / f"{name}.yaml"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.unlink(missing_ok=True)
    if isinstance(content, Path):
        file.symlink_to(content)
    elif content is not None:
        file.write_text(content, encoding="utf-8")


def _item_text(item_id: str, title: str) -> str:
    return f"id: {item_id}\ntitle: {title}\nlabels: {{level: high}}\nbody: 'reads: []'\npath: a\n"


_ONE = "catalogue/core/one"
_FIRST = _item_text("one", "first")
_OUTSIDE = Path("outside.yaml")


_HELD = "hunter2pw"
_ADDRESS = f"https://bot:{_HELD}@x.example/r.git"


@pytest.mark.parametrize(
    ("stored", "says"),
    [
        pytest.param(
            f"location: {_ADDRESS}\nlocation: {_ADDRESS}\n", "line 2 is not valid", id="twice"
        ),
        pytest.param(
            f"type: sigma\nfrom: git\nlocation: [{_ADDRESS}]\n",
            "the value of location is not valid",
            id="a_value_of_the_wrong_kind",
        ),
        pytest.param(
            "type: sigma\nfrom: git\n", "the value of location is missing", id="a_key_missing"
        ),
        pytest.param(
            f"type: sigma\nfrom: git\nlocation: {_ADDRESS}\n",
            "its content is not valid",
            id="the_whole_refused",
        ),
        pytest.param(f"every: !!int {_HELD}\n", "its content is not valid", id="unbuildable"),
    ],
)
def test_a_feed_file_that_does_not_load_gives_its_reason_in_fixed_words(api, app, stored, says):
    app.state.gitcrud.repo.publish({"config/feeds/held.yaml": stored}, "cfg: held")

    one = api.get(f"{FEEDS}/held")
    over = put(api, f"{FEEDS}/held", feed_body())
    [swept] = read_feed_files(app.state.gitcrud).broken

    # A file that parses is there for a create, whatever its model says of it.
    assert (one.status_code, over.status_code) in ((409, 409), (409, 412)), one.text
    given = [one.json()["detail"], str(swept)]
    if over.status_code == 409:
        given.append(over.json()["detail"])
    assert all(says in text for text in given), given
    assert _HELD not in " ".join([*given, over.text])


@pytest.mark.parametrize(
    ("writes", "titles", "broken"),
    [
        pytest.param([(_ONE, _item_text("one", "other"))], {"one": "other"}, [], id="changed"),
        pytest.param(
            [("catalogue/core/two", _item_text("two", "second"))],
            {"one": "first", "two": "second"},
            [],
            id="new",
        ),
        pytest.param([(_ONE, None)], {}, [], id="deleted"),
        pytest.param([(_ONE, "[not: valid")], {}, [_ONE], id="damaged"),
        pytest.param([(_ONE, "[not: valid"), (_ONE, _FIRST)], {"one": "first"}, [], id="mended"),
        pytest.param([(_ONE, _FIRST)], {"one": "first"}, [], id="same_bytes"),
        pytest.param([(_ONE, _OUTSIDE)], {}, [_ONE], id="linked_out"),
    ],
)
def test_the_next_read_has_what_the_files_hold(api, app, tmp_path, writes, titles, broken):
    add_feed(api)
    _write(app, _ONE, _FIRST)
    gc = app.state.gitcrud
    outside = tmp_path / _OUTSIDE
    outside.write_text(_FIRST, encoding="utf-8")

    def seen() -> tuple[dict[str, str], list[str], dict[str, str], list[str]]:
        files = read_feed_files(gc)
        answer = api.get(f"{FEEDS}/core/items").json()
        return (
            {item_id: item.title for item_id, item in files.items.get("core", {}).items()},
            [error.path for error in files.broken],
            {row["id"]: row["title"] for row in answer["items"]},
            answer["unreachable"],
        )

    assert seen() == ({"one": "first"}, [], {"one": "first"}, [])
    for name, content in writes:
        _write(app, name, outside if content == _OUTSIDE else content)
        after = seen()

    assert after == (titles, broken, titles, broken)


def test_no_read_parses_the_files_that_grow_with_a_feed_while_it_holds_the_tree(
    api, app, monkeypatch
):
    add_feed(api)
    add_group(api)
    rule = rule_name("wef", "core", "one")
    _write(app, _ONE, _FIRST)
    _write(app, f"rules/{rule}", "origin: {feed: core, item: one, source: wef}\n")
    hunt = "customers: [org_a]\ncustomer_tenant_ids: {org_a: [org_a]}\n"
    hunt += f"org_lists: {{a: [org_a]}}\nrules:\n- {{rule_name: {rule}, orgs: a}}\n"
    _write(app, "hunts/feeds_wef", hunt)
    gc = app.state.gitcrud
    held: list[str] = []

    def noted(name: str) -> None:
        scaled = any(folder in name for folder in ("/catalogue/", "/rules/", "/hunts/"))
        if scaled and gc.repo._lock._is_owned():
            held.append(Path(name).stem)

    _on_parse(monkeypatch, noted)
    asked = {"feed": "core", "match": {"level": ["high"]}, "orgs": ["org_a"]}
    reads = {
        "feeds": lambda: api.get(FEEDS),
        "items": lambda: api.get(f"{FEEDS}/core/items"),
        "item": lambda: api.get(f"{FEEDS}/core/items/one"),
        "choice": lambda: api.get(f"{FEEDS}/core/items/one/choice"),
        "groups": lambda: api.get(GROUPS),
        "group": lambda: api.get(f"{GROUPS}/windows"),
        "preview": lambda: api.post(f"{GROUPS}/preview", json=asked),
        "what_waits": lambda: api.get("/api/v1/rule-decisions"),
        "stopped_by_a_fetch": lambda: take_running_rules(gc, "core")(),
        "a_fetch": lambda: _snapshot(gc, "core"),
    }
    under: dict[str, list[str]] = {}

    for label, read in reads.items():
        # Nothing is kept, as after a restart.
        gc._derived = DerivedFiles()
        read()
        under[label], held[:] = list(held), []

    # The one is the item asked for, a single file read by name.
    by_name = {"item": ["one"], "choice": ["one"]}
    assert {label: names for label, names in under.items() if names} == by_name


def test_reads_on_two_threads_see_whole_files_while_a_third_writes(api, app):
    add_feed(api)
    add_items(app, "core", {"id": "one", "title": "even"}, {"id": "two", "title": "kept"})
    gc = app.state.gitcrud
    done = threading.Event()
    seen: list[tuple[str, ...]] = []
    failed: list[Exception] = []
    started = [threading.Event(), threading.Event()]

    def reader(read_once: threading.Event) -> None:
        try:
            while not done.is_set():
                items = read_feed_files(gc).items["core"]
                seen.append(tuple(items[item_id].title for item_id in ("one", "two")))
                read_once.set()
        except Exception as exc:  # a thread's failure is otherwise lost
            failed.append(exc)

    readers = [threading.Thread(target=reader, args=(event,), daemon=True) for event in started]
    for thread in readers:
        thread.start()
    try:
        assert all(event.wait(60) for event in started), failed
        for turn in range(20):
            title = "odd" if turn % 2 else "even"
            doc = {"id": "one", "title": title, "body": "reads: []", "path": "a.yaml"}
            gc.put("catalogue", "core/one", doc, "test")
    finally:
        done.set()
        for thread in readers:
            thread.join(60)

    assert not any(thread.is_alive() for thread in readers)
    assert failed == []
    assert set(seen) <= {("even", "kept"), ("odd", "kept")}
    assert read_feed_files(gc).items["core"]["one"].title == "odd"


_SIGMAHQ = 3163


def _on_parse(monkeypatch, note: Callable[[str], None]) -> None:
    """Call *note* with the name of each YAML text parsed, by either of the two parsers."""
    for module, attr in ((yaml_utils, "_safe_load"), (engine, "yaml_load_stored")):
        load = getattr(module, attr)

        def noted(raw: Any, name: str, load: Callable = load) -> Any:
            note(name)
            return load(raw, name)

        monkeypatch.setattr(module, attr, noted)


@pytest.fixture
def parsed(monkeypatch) -> list[str]:
    """The name of each YAML text parsed from here on."""
    names: list[str] = []
    _on_parse(monkeypatch, names.append)
    return names


def test_a_read_parses_a_schema_file_only_after_it_changes(
    api, api_settings, sample_source, parsed
):
    add_source(api, api_settings, sample_source)
    schemas = Path(api_settings.schemas.schemas_dir)
    decisions = "/api/v1/rule-decisions"

    def of_the_schema() -> list[str]:
        folders = {"registries", "common-header"}
        return [
            name
            for name in parsed
            if Path(name).is_relative_to(schemas) or folders & set(Path(name).parts)
        ]

    assert api.get(decisions).status_code == 200
    parsed.clear()
    assert [api.get(url).status_code for url in (decisions, FEEDS)] == [200, 200]
    assert of_the_schema() == []

    events = schemas / "meta" / "events.yaml"
    events.write_text(
        "columns:\n  - {name: event_name, type: string}\n  - {name: event_code, type: string}\n",
        encoding="utf-8",
    )
    assert api.get(decisions).status_code == 200
    assert of_the_schema() == [str(events)]


def test_a_feed_the_size_of_sigmahq_is_read_again_without_parsing_it(api, app, parsed):
    add_feed(api)
    add_group(api)
    entries = []
    for n in range(_SIGMAHQ):
        item = f"item-{n:04d}"
        rule = rule_name("wef", "core", item)
        entries.append(f"- {{rule_name: {rule}, orgs: a}}\n")
        _write(app, f"catalogue/core/{item}", _item_text(item, item))
        origin = f"origin: {{feed: core, item: {item}, source: wef}}\n"
        _write(app, f"rules/{rule}", origin)
    hunt = (
        "customers: [org_a]\ncustomer_tenant_ids: {org_a: [org_a]}\n"
        "org_lists: {a: [org_a]}\nrules:\n"
    )
    _write(app, "hunts/feeds_wef", hunt + "".join(entries))
    gc = app.state.gitcrud
    asked = {"feed": "core", "match": {"level": ["high"]}, "orgs": ["org_a"]}
    reads = {
        "feeds": lambda: api.get(FEEDS),
        "items": lambda: api.get(f"{FEEDS}/core/items"),
        "item": lambda: api.get(f"{FEEDS}/core/items/item-0001"),
        "groups": lambda: api.get(GROUPS),
        "group": lambda: api.get(f"{GROUPS}/windows"),
        "preview": lambda: api.post(f"{GROUPS}/preview", json=asked),
    }
    for read in reads.values():
        read()
    take_running_rules(gc, "core")()
    parsed.clear()

    answers = {label: read() for label, read in reads.items()}
    stopped_by_a_fetch = take_running_rules(gc, "core")()

    scaled = ("/catalogue/", "/rules/", "/hunts/")
    # The one is the file the item route was asked for, read by itself.
    again = [Path(name).stem for name in parsed if any(folder in name for folder in scaled)]
    assert again == ["item-0001"]
    assert {answer.status_code for answer in answers.values()} == {200}
    assert answers["group"].json()["counts"]["running"] == _SIGMAHQ
    assert len(stopped_by_a_fetch) == _SIGMAHQ
    assert len(take_hunt_entries(gc)()["wef"]) == _SIGMAHQ


TUNINGS = "/api/v1/rule-tunings"


def test_a_tuning_is_written_changed_and_removed_and_names_what_it_touches(api, app, remote):
    add_feed(api)
    high = {"level": "high"}
    add_items(app, "core", {"id": "a", "labels": high}, {"id": "b", "labels": high}, {"id": "c"})
    add_group(api)
    path = f"{TUNINGS}/backup"
    before = _contents(app)

    planned = put(api, path, tuning("backup"), dry_run=True)
    assert planned.json()["touches_total"] == 2
    assert _contents(app) == before

    made = put(api, path, tuning("backup", ["a", "c"]))
    assert made.status_code == 200, made.text
    assert made.json()["touches"] == [{"feed": "core", "id": "a", "title": "a", "left_out": {}}]
    assert put(api, path, tuning("other")).status_code == 412
    taken = put(api, f"{TUNINGS}/BACKUP", tuning("other"))
    assert (taken.status_code, taken.json()["code"]) == (409, "name_taken")

    changed = put(api, path, tuning("backup", ["c"]), etag=made.headers["ETag"])
    assert (changed.json()["touches"], changed.json()["touches_total"]) == ([], 0)
    assert "touches no rule" in changed.json()["detail"]
    read = api.get(path)
    assert (read.json()["tuning"], read.headers["ETag"]) == (
        tuning("backup", ["c"]),
        changed.headers["ETag"],
    )
    assert [row["name"] for row in api.get(TUNINGS).json()["items"]] == ["backup"]

    gone = api.delete(path, headers={"If-Match": read.headers["ETag"]})
    assert gone.status_code == 200, gone.text
    assert api.get(path).status_code == 404
    assert put(api, path, {"title": "no filter"}).status_code == 422


def test_a_tuning_is_written_past_a_rule_whose_origin_is_damaged(api, app):
    origin = {"feed": ["core"], "item": "a", "source": "wef", "text": "reads: [a]"}
    app.state.gitcrud.put_many([("rules", "bad", {"origin": origin})], "test", "cfg: rule")

    made = put(api, f"{TUNINGS}/backup", tuning("backup"))

    assert made.status_code == 200, made.text


def test_a_tuning_value_of_another_type_is_a_change(api):
    path = f"{TUNINGS}/backup"
    etag = put(api, path, tuning(1) | {"title": "One"}).headers["ETag"]

    changed = put(api, path, tuning(True) | {"title": "One"}, etag=etag)

    assert changed.status_code == 200, changed.text
    read = api.get(path)
    assert read.json()["tuning"]["filter"]["selection"]["a"] is True
    assert read.headers["ETag"] == changed.headers["ETag"]


def test_a_dry_run_refuses_a_tuning_whose_file_would_be_too_large(api):
    # Each id takes a line of its own in the file, past what the values alone come to.
    body = tuning("backup", [f"{number:05}" for number in range(8000)])

    planned = put(api, f"{TUNINGS}/backup", body, dry_run=True)

    written = put(api, f"{TUNINGS}/backup", body)
    assert (planned.status_code, written.status_code) == (400, 400)
    assert "the most is 65536" in planned.text


def _sources(app, **columns: set[str]) -> None:
    """Have the pass bind to a source of each name with these columns."""
    views = {
        name: SourceView(name, "dfe", name, frozenset(held), {}) for name, held in columns.items()
    }
    deps = app.state.rule_pass._deps
    app.state.rule_pass._deps = lambda: replace(deps(), sources=lambda: Sources(views))


def test_a_tuning_write_says_which_rules_cannot_take_it(api, app):
    add_feed(api)
    high = {"labels": {"level": "high"}, "body": "reads: [a]"}
    add_items(app, "core", {"id": "a", **high}, {"id": "b", **high, "body": "reads: [c]"})
    add_group(api)
    _sources(app, wef={"a"}, dns={"a", "user"})
    path, body = f"{TUNINGS}/backup", tuning("backup", on="user")

    planned = put(api, path, body, dry_run=True)
    made = put(api, path, body)

    why = {"wef": "the rule tuning 'backup' tests user"}
    for answer in (planned, made):
        said = {row["id"]: row["left_out"] for row in answer.json()["touches"]}
        assert said == {"a": why, "b": {}}
    assert api.get(path).json()["touches"][0]["left_out"] == {}


def test_a_tuning_touches_a_rule_by_the_text_it_runs(api, app):
    add_feed(api)
    linux = {"labels": {"level": "high", "product": "linux"}}
    add_items(app, "core", {"id": "a", **linux})
    add_group(api)
    body = tuning("backup")
    assert put(api, f"{TUNINGS}/backup", body, dry_run=True).json()["touches_total"] == 0
    origin = {"feed": "core", "item": "a", "source": "wef", "text": "labels: {product: windows}"}
    app.state.gitcrud.put("rules", "wef_a", {"name": "a", "origin": origin}, "test")

    planned = put(api, f"{TUNINGS}/backup", body, dry_run=True)

    assert [row["id"] for row in planned.json()["touches"]] == ["a"]


def test_a_rule_whose_origin_holds_a_list_stops_no_tuning_call(api, app):
    add_feed(api)
    origin = {"feed": ["core"], "item": "a", "source": "wef"}
    app.state.gitcrud.put("rules", "wef_a", {"name": "a", "origin": origin}, "test")

    assert put(api, f"{TUNINGS}/backup", tuning("backup")).status_code == 200
    assert api.get(TUNINGS).status_code == 200


def test_a_tuning_names_the_files_that_can_hide_rules(api, app):
    add_feed(api)
    broken = app.state.gitcrud.repo_path / "config/rule_groups/broken.yaml"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("feed: [")

    planned = put(api, f"{TUNINGS}/backup", tuning("backup"), dry_run=True).json()

    assert planned["unreachable"] == ["rule_groups/broken"]
    assert planned["detail"] == "It touches no rule that can be read"


@pytest.mark.parametrize("method", ["list", "get", "put", "delete", "file"])
def test_a_caller_bound_to_an_org_is_turned_away_from_tunings(api, app, method):
    path = f"{TUNINGS}/backup"
    etag = put(api, path, tuning("backup")).headers["ETag"]
    _org_admin(api, app, "org_a")

    match method:
        case "list":
            answer = api.get(TUNINGS)
        case "get":
            answer = api.get(path)
        case "put":
            answer = put(api, path, tuning("other"), etag=etag)
        case "delete":
            answer = api.delete(path, headers={"If-Match": etag})
        case _:
            answer = api.get("/api/v1/gitops/classes/rule_tunings/resources/backup/vars")

    assert answer.status_code == 403, answer.text
    assert app.state.gitcrud.get("rule_tunings", "backup") == tuning("backup")


def test_a_caller_bound_to_an_org_reads_a_tuning_decision_in_general_words(api, app):
    add_feed(api)
    add_items(app, "core", {"id": "a", "labels": {"level": "high"}, "body": "reads: [a]"})
    add_group(api)
    _sources(app, wef={"a"})
    for name in ("backup", "scanner"):
        made = put(api, f"{TUNINGS}/{name}", tuning(name, on="user"))
        assert made.status_code == 200, made.text

    def said() -> list[tuple[str, str]]:
        rows = api.get("/api/v1/rule-decisions").json()["items"]
        return [(row["source"], row["detail"]) for row in rows if row["source"]]

    whole = said()
    _org_admin(api, app, "org_a")

    assert all(name in row[1] for name, row in zip(("backup", "scanner"), whole, strict=True))
    assert all("tests user" in detail for _, detail in whole)
    assert said() == [("wef", "a rule tuning can't be used on this source")]


def _pack_record(app, name: str, *refs: str, orgs: tuple[str, ...] = ("org_a",)) -> None:
    """Store the install record of a pack that lists *refs*, each a ``kind/name``."""
    listed = (ref.split("/") for ref in refs)
    objects = [{"kind": kind, "id": held, "hash": "0" * 64} for kind, held in listed]
    doc = {"name": name, "version": "1.0.0", "orgs": list(orgs), "objects": objects}
    doc |= {"console": [], "lost_sources": []}
    app.state.gitcrud.put("packs", name, doc, "test")


def _packs_named(api: TestClient, *urls: str) -> dict[str, str | None]:
    """The pack each row of *urls* names, which its single read gives too."""
    found: dict[str, str | None] = {}
    for url in urls:
        listed = api.get(url)
        assert listed.status_code == 200, listed.text
        for row in listed.json()["items"]:
            single = api.get(f"{url}/{row['name']}")
            assert single.status_code == 200, single.text
            assert single.json()["pack"] == row["pack"]
            found[row["name"]] = row["pack"]
    return found


def _rewrite(api: TestClient, path: str, body: dict) -> str | None:
    """Replace what is at *path*, and return the pack the answer names."""
    response = put(api, path, body, etag=api.get(path).headers["ETag"])
    assert response.status_code == 200, response.text
    return response.json()["pack"]


def _remove(api: TestClient, path: str) -> str | None:
    """Remove what is at *path*, and return the pack the answer names."""
    response = api.delete(path, headers={"If-Match": api.get(path).headers["ETag"]})
    assert response.status_code == 200, response.text
    return response.json()["pack"]


def test_a_feed_and_group_name_the_pack_whose_record_lists_them(api, app):
    add_feed(api)
    add_feed(api, "mine")
    add_group(api)
    add_group(api, "own", feed="mine")
    _pack_record(app, "bakery", "feeds/core", "rule_groups/windows")

    named = _packs_named(api, FEEDS, GROUPS)

    assert named == {"core": "bakery", "mine": None, "windows": "bakery", "own": None}
    group = {"feed": "core", "match": {}, "orgs": ["org_a"]}
    assert _rewrite(api, f"{FEEDS}/core", feed_body(every="1h")) == "bakery"
    assert _rewrite(api, f"{GROUPS}/windows", group) == "bakery"
    assert _rewrite(api, f"{FEEDS}/mine", feed_body(every="1h")) is None
    assert _rewrite(api, f"{GROUPS}/own", {**group, "feed": "mine"}) is None
    assert _remove(api, f"{GROUPS}/windows") == "bakery"
    assert _remove(api, f"{FEEDS}/core") == "bakery"
    assert _remove(api, f"{GROUPS}/own") is None
    assert _remove(api, f"{FEEDS}/mine") is None


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("a: [", id="not_yaml"),
        pytest.param("name: bakery\n", id="cut_short"),
        pytest.param("version: 9999-12-31T23:59:59.9999999Z\n", id="date_past_9999"),
        pytest.param("objects: !!omap [{a: 1}, {a: 2}]\n", id="unbuildable_map"),
    ],
)
def test_a_damaged_pack_record_fails_no_feed_or_group_read(api, app, text):
    add_feed(api)
    add_feed(api, "mine")
    add_group(api)
    _pack_record(app, "bakery", "feeds/core", "rule_groups/windows")
    _pack_record(app, "dairy", "feeds/mine")
    app.state.gitcrud.repo.publish({"packs/bakery.yaml": text}, "hand edit")

    named = _packs_named(api, FEEDS, GROUPS)

    assert named == {"core": None, "mine": "dairy", "windows": None}


@pytest.mark.parametrize(
    ("also", "named"),
    [
        pytest.param([], None, id="no_packs_read"),
        pytest.param(["packs:read"], "bakery", id="packs_read"),
    ],
)
def test_a_pack_is_named_only_to_a_caller_who_may_read_packs(api, app, also, named):
    add_feed(api)
    add_group(api)
    _pack_record(app, "bakery", "feeds/core", "rule_groups/windows")
    may = ["feeds:read", "feeds:write", "rule_groups:read", "rule_groups:write", *also]
    role = {"name": "curator", "permissions": may, "scoped": False}
    created = api.post("/api/v1/auth/roles", json=role)
    assert created.status_code == 201, created.text
    app.state.group_store.create("curators", roles=["curator"])
    _, key = app.state.api_key_store.create("curator", groups=["curators"])
    del api.headers["Authorization"]
    api.headers["X-API-Key"] = key

    assert _packs_named(api, FEEDS, GROUPS) == {"core": named, "windows": named}
    group = {"feed": "core", "match": {}, "orgs": ["org_a"]}
    assert _rewrite(api, f"{FEEDS}/core", feed_body(every="1h")) == named
    assert _rewrite(api, f"{GROUPS}/windows", group) == named
    assert _remove(api, f"{GROUPS}/windows") == named
    assert _remove(api, f"{FEEDS}/core") == named


@pytest.mark.parametrize(
    ("installed_for", "named"),
    [
        pytest.param(("org_a",), "bakery", id="their_org"),
        pytest.param(("org_b",), None, id="another_org"),
    ],
)
def test_an_org_is_told_of_the_packs_installed_for_it(api, app, installed_for, named):
    add_feed(api)
    add_group(api, orgs=["org_a", "org_b"])
    _pack_record(app, "bakery", "rule_groups/windows", orgs=installed_for)
    _org_admin(api, app, "org_a")

    listed = [pack["name"] for pack in api.get("/api/v1/packs").json()["items"]]

    assert _packs_named(api, GROUPS) == {"windows": named}
    assert listed == ([named] if named else [])


@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param(f"{FEEDS}/core", feed_body(every="1h"), id="set_feed"),
        pytest.param(f"{FEEDS}/core", None, id="remove_feed"),
        pytest.param(
            f"{GROUPS}/windows", {"feed": "core", "match": {}, "orgs": ["org_a"]}, id="set_group"
        ),
        pytest.param(f"{GROUPS}/windows", None, id="remove_group"),
        pytest.param("/api/v1/rule-tunings/backup", tuning("other"), id="set_tuning"),
        pytest.param("/api/v1/rule-tunings/backup", None, id="remove_tuning"),
    ],
)
def test_a_write_reads_nothing_after_its_commit(api, app, monkeypatch, path, body):
    # The engine's own pass reads the repo too, on a thread of its own.
    assert app.state.merged_deploy_converge.close(30)
    add_feed(api)
    if path.startswith(GROUPS):
        add_group(api)
    if path.startswith(TUNINGS):
        assert put(api, path, tuning("backup")).status_code == 200
    _pack_record(app, "bakery", "feeds/core", "rule_groups/windows")
    etag = api.get(path).headers["ETag"]
    gc, audited, passes = app.state.gitcrud, [], []
    modules = {FEEDS: feeds_module, GROUPS: groups_module, TUNINGS: tunings_module}
    module = modules[path.rpartition("/")[0]]
    monkeypatch.setattr(module, "audit_resource_change", lambda *line: audited.append(line[2]))
    monkeypatch.setattr(app.state.rule_feeds_pass, "request", lambda: passes.append(1))
    commit = gc.put_many

    def commit_then_lose_the_repo(*args, **kwargs):
        landed = commit(*args, **kwargs)
        for read in ("taken", "get", "list"):
            monkeypatch.setattr(gc, read, lambda *_: pytest.fail("read after the commit"))
        return landed

    monkeypatch.setattr(gc, "put_many", commit_then_lose_the_repo)

    if body is None:
        answer = api.delete(path, headers={"If-Match": etag})
    else:
        answer = put(api, path, body, etag=etag)

    assert answer.status_code == 200, answer.text
    assert path.startswith(TUNINGS) or answer.json()["pack"] == "bakery"
    assert audited == [path.rpartition("/")[2]]
    assert passes


@pytest.mark.parametrize("url", [FEEDS, f"{FEEDS}/core", GROUPS, f"{GROUPS}/windows"])
def test_the_org_registry_is_read_before_the_deploy_repo_is_held(api, app, monkeypatch, url):
    add_feed(api)
    add_group(api)
    may = ["feeds:read", "rule_groups:read"]
    role = {"name": "curator", "permissions": may, "scoped": False}
    assert api.post("/api/v1/auth/roles", json=role).status_code == 201
    app.state.group_store.create("curators", roles=["curator"])
    _, key = app.state.api_key_store.create("curator", groups=["curators"])
    del api.headers["Authorization"]
    api.headers["X-API-Key"] = key
    held: list[bool] = []
    orgs = app.state.org_registry.list

    def listed():
        held.append(app.state.gitcrud.repo._lock._is_owned())
        return orgs()

    monkeypatch.setattr(app.state.org_registry, "list", listed)

    assert api.get(url).status_code == 200
    assert set(held) == {False}


@pytest.mark.parametrize("libyaml", [True, False])
def test_the_pack_records_are_parsed_once_and_not_again_while_unchanged(
    api, app, monkeypatch, libyaml
):
    monkeypatch.setattr(yaml, "__with_libyaml__", libyaml)
    # The engine's own pass reads the records too, on a thread of its own.
    assert app.state.merged_deploy_converge.close(30)
    for name in ("core", "mine", "other"):
        add_feed(api, name)
        add_group(api, name, feed=name)
    _pack_record(app, "bakery", "feeds/core", "rule_groups/core")
    _pack_record(app, "dairy", "feeds/mine", "rule_groups/mine")
    app.state.gitcrud._derived = DerivedFiles()
    parse, parsed = InstallRecord.parse, []
    monkeypatch.setattr(
        InstallRecord, "parse", lambda name, doc: parsed.append(name) or parse(name, doc)
    )

    def records_parsed(url: str) -> list[str]:
        parsed.clear()
        assert api.get(url).status_code == 200
        return sorted(parsed)

    assert records_parsed(FEEDS) == ["bakery", "dairy"]
    for url in (FEEDS, GROUPS, f"{FEEDS}/core", f"{GROUPS}/mine"):
        assert records_parsed(url) == []
