#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_feed_fetch.py
#  Purpose:      A fetch commits one change to a feed's catalogue, or nothing
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Fetches of a files feed over a real deploy repo, and the git reader over a real repository."""

import asyncio
import base64
import contextlib
import gzip
import io
import json
import os
import re
import socket
import struct
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BufferedIOBase
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, unquote, urlsplit
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
import yaml
from dulwich import porcelain
from dulwich.objects import Commit, ObjectID
from dulwich.refs import Ref
from dulwich.repo import Repo
from dulwich.server import DictBackend
from dulwich.web import make_wsgi_chain
from pydantic import ValidationError
from scalo.logger import logger
from scalo.outbound import BlockedUrlError
from urllib3 import HTTPResponse, PoolManager

from dfe_engine.feeds import upstream
from dfe_engine.feeds.fetch import FetchDeps, FetchState, fetch_feed, review_waiting
from dfe_engine.feeds.lease import Held, LeaseLostError, _renew
from dfe_engine.feeds.models import SECRET_PREFIX, Feed
from dfe_engine.feeds.pack_bounds import PackTooLargeError, check_pack
from dfe_engine.feeds.reach import check_reach
from dfe_engine.feeds.schedule import FeedFetcher
from dfe_engine.feeds.upstream import (
    MAX_FILE_BYTES,
    Bounds,
    Deadline,
    UpstreamError,
    _hold_replies,
    _same_place,
    read_directory,
    read_git,
    read_valhalla,
)
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.forge import ForgejoForge
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.schema.lock import SchemaLock, SchemaLockError
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import DFESettings, SecretsSettings
from tests.support.deploy_remote import edit_branch, remote_files, seeded_remote
from tests.support.feed_types import NAME, MadeUpType, item_file
from tests.support.git_https import https_git_server

_CATALOGUE = ("config/catalogue/",)
DIRECT = WritePosture(environment="dev", mode="solo")
REVIEWED = WritePosture(environment="production", mode="team")
ROOMY = Bounds(bytes=64 * 1024**2, files=1000)
MIB = 1024**2


class _Quiet(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return None


class Lab:
    """One files feed, its directory, and a deploy repo that pushes to a remote."""

    def __init__(self, tmp_path: Path) -> None:
        self.remote, branch = seeded_remote(tmp_path)
        repo = GitopsRepo(
            local_path=str(tmp_path / "deploy"),
            repo_url=str(self.remote),
            branch=branch,
            push=True,
        )
        repo.ensure()
        self.crud = GitCrud(repo, default_registry())
        self.settings = DFESettings(env="dev", config_dir=str(tmp_path / "engine"))
        self.source = tmp_path / "engine" / "upstream"
        self.source.mkdir(parents=True)
        self.types = {NAME: MadeUpType()}
        self.held: Held | None = Held()
        self.secrets: Any | None = None
        self.posture = DIRECT
        self.feed()

    @contextmanager
    def lease(self, name: str) -> Generator[Held | None]:
        yield self.held

    def deps(self) -> FetchDeps:
        return FetchDeps(
            crud=self.crud,
            posture=self.posture,
            settings=self.settings,
            types=self.types,
            secrets=self.secrets,
            work_dir=self.source.parent / "cache",
            lease=self.lease,
        )

    def put(self, cls: str, name: str, doc: dict[str, Any]) -> None:
        self.crud.put_many([(cls, name, doc)], "test", f"cfg: {name}")

    def delete(self, cls: str, name: str) -> None:
        self.crud.put_many([], "test", f"cfg: {name}", deletions=[(cls, name)])

    def feed(self, **changes: Any) -> None:
        doc = {"type": NAME, "from": "files", "location": "upstream", **changes}
        self.put("feeds", "core", doc)

    def secret_not_stored(self) -> None:
        """Name a secret an empty file store does not hold."""
        root = str(self.source.parent / "secrets")
        self.secrets = build_secrets(SecretsSettings(provider="file", path=root))
        self.feed(secret_path=f"{SECRET_PREFIX}/absent")

    def secret_holding_nothing(self) -> None:
        """Name a secret whose stored value is blank."""
        root = str(self.source.parent / "secrets")
        self.secrets = build_secrets(SecretsSettings(provider="file", path=root))
        self.secrets.put(f"{SECRET_PREFIX}/blank", " \n")
        self.feed(secret_path=f"{SECRET_PREFIX}/blank")

    def upstream(self, path: str, *items: dict[str, Any]) -> None:
        (self.source / path).write_text(item_file(*items), encoding="utf-8")

    def fetch(self, **kwargs: Any):
        return fetch_feed(self.deps(), "core", actor="tester", **kwargs)

    def waiting(self) -> tuple[str, int] | None:
        """The review the feed's page shows."""
        heads = self.crud.repo.listed_branch_heads()
        # No limit: a slow host's git work would use one up before the forge is asked.
        return review_waiting(self.crud, "core", heads, self.posture.forge, Deadline())

    def items(self) -> list[str]:
        return [name for name in self.crud.list("catalogue") if not name.endswith("/_fetch")]

    def commits(self) -> int:
        with Repo(str(self.crud.repo.path)) as repo:
            return len(list(repo.get_walker()))

    def running(self, count: int, *, held: tuple[int, ...] = ()) -> None:
        """A group asking for every item, and a rule running from each of the first *count*.

        The generated hunt holds those of *held* for its one org.
        """
        self.put("rule_groups", "all", {"feed": "core", "match": {}, "orgs": ["acme"]})
        rules = [
            (
                "rules",
                f"wef_{at}",
                {
                    "rule_id": at,
                    "origin": {"feed": "core", "item": f"i{at}", "source": "wef"},
                    # The last has no title of its own.
                    **({"name": f"Rule {at}"} if at < count - 1 else {}),
                },
            )
            for at in range(count)
        ]
        entries = [
            {"rule_name": f"wef_{at}", "orgs": "a"}
            | ({"held": {"acme": {"matches": 500}}} if at in held else {})
            for at in range(count)
        ]
        hunt = {
            "customers": ["acme"],
            "customer_tenant_ids": {"acme": ["t-acme"]},
            "org_lists": {"a": ["acme"]},
            "rules": entries,
        }
        self.crud.put_many([*rules, ("hunts", "feeds_wef", hunt)], "test", "cfg: rules")


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_a_fetch_commits_the_difference_as_one_change(lab):
    lab.upstream("a.yaml", {"id": "one"}, {"id": "two"})
    lab.upstream("b.yaml", *[{"id": f"n{at}"} for at in range(300)])
    before = lab.commits()

    first = lab.fetch()

    assert first.state is FetchState.FETCHED, first.detail
    assert len(lab.items()) == 302
    assert lab.commits() == before + 1
    assert lab.fetch().state is FetchState.UNCHANGED
    assert lab.commits() == before + 1

    lab.upstream("a.yaml", {"id": "one", "title": "New name"})
    second = lab.fetch()

    assert second.state is FetchState.FETCHED
    assert lab.crud.get("catalogue", "core/one")["title"] == "New name"
    assert "core/two" not in lab.items()
    assert lab.crud.get("catalogue", "core/_fetch")["revision"] == second.revision
    pushed = remote_files(lab.remote, _CATALOGUE)
    assert "config/catalogue/core/two.yaml" not in pushed
    assert "config/catalogue/core/one.yaml" in pushed


@pytest.mark.parametrize(
    ("break_it", "state", "says"),
    [
        pytest.param(lambda lab: lab.feed(enabled=False), FetchState.OFF, "switched off", id="off"),
        pytest.param(
            lambda lab: lab.delete("feeds", "core"), FetchState.FAILED, "no feed", id="removed"
        ),
        pytest.param(
            lambda lab: lab.feed(type="nope"), FetchState.FAILED, "no feed type", id="unknown_type"
        ),
        pytest.param(
            lambda lab: lab.feed(location="gone"),
            FetchState.FAILED,
            "no directory",
            id="no_directory",
        ),
        pytest.param(
            lambda lab: lab.feed(location="https://localhost/r.git", **{"from": "git"}),
            FetchState.FAILED,
            "is blocked",
            id="blocked_host",
        ),
        pytest.param(
            lambda lab: lab.crud.repo.publish(
                {"config/rule_groups/bad.yaml": "surprise: 1\n"}, "cfg: by hand"
            ),
            FetchState.FAILED,
            "rule_groups/bad",
            id="unreadable_group",
        ),
        pytest.param(
            lambda lab: lab.crud.repo.publish(
                {"config/rule_choices/core/one.yaml": "{}\n"}, "cfg: by hand"
            ),
            FetchState.FAILED,
            "rule_choices/core/one",
            id="empty_choice",
        ),
        pytest.param(
            Lab.secret_not_stored,
            FetchState.FAILED,
            "from the file backend: SecretNotFoundError, No such file or directory",
            id="no_secret_stored",
        ),
        pytest.param(
            Lab.secret_holding_nothing,
            FetchState.FAILED,
            "secret_path holds no value",
            id="blank_secret",
        ),
        pytest.param(lambda lab: setattr(lab, "held", None), FetchState.BUSY, "", id="leased"),
        pytest.param(lambda lab: lab.held.lost.set(), FetchState.FAILED, "lease", id="lease_lost"),
    ],
)
def test_a_fetch_that_cannot_run_writes_nothing(lab, break_it, state, says):
    lab.upstream("a.yaml", {"id": "one"})
    break_it(lab)
    before = lab.commits()

    result = lab.fetch()

    assert result.state is state, result.detail
    assert says in result.detail
    assert lab.commits() == before


@pytest.mark.parametrize("kind", ["rule_choices", "rules", "hunts"])
def test_a_fetch_that_cannot_list_a_directory_writes_nothing(lab, kind: str):
    lab.upstream("a.yaml", {"id": "one"})
    lab.put("rule_choices", "core/one", {"off": True})
    lab.running(1)
    before = lab.commits()
    closed = lab.crud.repo_path / f"config/{kind}"
    closed.chmod(0)
    try:
        result = lab.fetch()
    finally:
        closed.chmod(0o755)

    assert result.state is FetchState.FAILED, result.detail
    assert kind in result.detail
    assert lab.commits() == before


def test_items_holding_more_than_a_fetch_may_write_fail_it(lab):
    lab.settings.feeds.max_bytes = MIB
    repeats = "".join(f"  - {{id: i{at}, title: *long}}\n" for at in range(8))
    text = f"long: &long {'x' * (MIB // 4)}\nitems:\n{repeats}"
    (lab.source / "a.yaml").write_text(text, encoding="utf-8")
    before = lab.commits()

    result = lab.fetch()

    assert result.state is FetchState.FAILED, result.detail
    assert "items hold over" in result.detail
    assert lab.commits() == before


def test_a_large_removal_waits_for_the_hash_of_its_list(lab):
    lab.settings.feeds.large_removal_rules = 1
    lab.upstream("a.yaml", *[{"id": f"i{at}"} for at in range(5)])
    assert lab.fetch().state is FetchState.FETCHED
    lab.running(5)
    lab.upstream("a.yaml", {"id": "i0"})
    before = lab.commits()

    held = lab.fetch()

    assert held.state is FetchState.HELD
    preview = lab.fetch(dry_run=True)
    assert (preview.state, preview.stops_hash) == (FetchState.PREVIEW, held.stops_hash)
    assert held.stops == ("wef_1", "wef_2", "wef_3", "wef_4")
    titles = {"wef_1": "Rule 1", "wef_2": "Rule 2", "wef_3": "Rule 3", "wef_4": "i4"}
    assert held.stops_titles == preview.stops_titles == titles
    assert lab.fetch(confirm="0" * 32).state is FetchState.HELD
    assert lab.commits() == before
    assert lab.fetch(confirm=held.stops_hash).state is FetchState.FETCHED
    assert lab.items() == ["core/i0"]


@pytest.mark.parametrize(
    ("held", "stops", "state"),
    [
        pytest.param((), "wef_1 wef_2 wef_3", FetchState.HELD, id="all_run"),
        pytest.param((1, 2), "wef_3", FetchState.FETCHED, id="held_for_every_org"),
    ],
)
def test_only_a_rule_an_org_runs_counts_as_stopped(lab, held, stops, state):
    lab.settings.feeds.large_removal_rules = 1
    lab.upstream("a.yaml", *[{"id": f"i{at}"} for at in range(4)])
    lab.fetch()
    lab.running(4, held=held)
    lab.upstream("a.yaml", {"id": "i0"})

    assert lab.fetch(dry_run=True).stops == tuple(stops.split())
    assert lab.fetch().state is state


@pytest.mark.parametrize("text", ["rules: [\n", "# cut\n"])
def test_a_hunt_that_does_not_read_counts_its_sources_rules_as_run(lab, text):
    lab.settings.feeds.large_removal_rules = 1
    lab.upstream("a.yaml", *[{"id": f"i{at}"} for at in range(4)])
    lab.fetch()
    lab.running(4)
    lab.upstream("a.yaml", {"id": "i0"})
    lab.crud.repo.publish({"config/hunts/feeds_other.yaml": text}, "cfg: by hand")
    assert lab.fetch(dry_run=True).stops == ("wef_1", "wef_2", "wef_3")
    lab.crud.repo.publish({"config/hunts/feeds_wef.yaml": text}, "cfg: by hand")

    held = lab.fetch()

    assert (held.state, held.stops) == (FetchState.HELD, ("wef_1", "wef_2", "wef_3"))


def test_a_group_with_no_org_asks_for_nothing(lab):
    lab.settings.feeds.large_removal_rules = 1
    ids = [f"i{at}" for at in range(4)]
    lab.upstream("a.yaml", *[{"id": name, "labels": {"k": "a"}} for name in ids])
    lab.fetch()
    lab.running(4)
    lab.put("rule_groups", "all", {"feed": "core", "match": {"k": ["a"]}, "orgs": ["acme"]})
    lab.put("rule_groups", "none", {"feed": "core", "match": {}, "orgs": []})
    lab.upstream("a.yaml", *[{"id": name, "labels": {"k": "b"}} for name in ids])

    result = lab.fetch()

    assert result.state is FetchState.HELD, result.detail
    assert result.stops == ("wef_0", "wef_1", "wef_2", "wef_3")


def _break(lab: Lab, name: str) -> None:
    # By hand, because the engine's own writes refuse such a file.
    lab.crud.repo.publish({f"config/catalogue/{name}.yaml": "surprise: 1\n"}, "cfg: by hand")


@pytest.mark.parametrize("name", ["core/two", "core/_fetch"])
def test_a_fetch_puts_a_broken_catalogue_file_right(lab, name: str):
    lab.upstream("a.yaml", {"id": "one"}, {"id": "two"})
    lab.fetch()
    _break(lab, name)

    result = lab.fetch()

    assert result.state is FetchState.FETCHED, result.detail
    assert lab.items() == ["core/one", "core/two"]
    assert "surprise" not in lab.crud.get("catalogue", name)
    assert lab.fetch().state is FetchState.UNCHANGED


@pytest.mark.parametrize(
    ("upstream", "state", "stops", "holds"),
    [
        pytest.param(
            item_file({"id": "i0"}), FetchState.HELD, ("wef_1",), "i0 i1", id="upstream_dropped_it"
        ),
        pytest.param("not: [", FetchState.FETCHED, (), "i0 i1", id="upstream_file_unread"),
    ],
)
def test_a_broken_item_that_runs_is_stopped_only_by_a_tree_read_whole(
    lab, upstream: str, state: FetchState, stops: tuple[str, ...], holds: str
):
    lab.settings.feeds.large_removal_rules = 0
    lab.upstream("a.yaml", {"id": "i0"}, {"id": "i1"})
    lab.fetch()
    lab.running(2)
    _break(lab, "core/i1")
    (lab.source / "a.yaml").write_text(upstream, encoding="utf-8")

    result = lab.fetch()

    assert (result.state, result.stops) == (state, stops), result.detail
    assert lab.items() == [f"core/{item}" for item in holds.split()]


def test_a_fetch_that_writes_nothing_new_is_unchanged(lab):
    lab.upstream("a.yaml", {"id": "one"})
    lab.upstream("b.yaml", {"id": "two"})
    lab.fetch()
    _break(lab, "core/two")
    (lab.source / "b.yaml").write_text("not: [", encoding="utf-8")

    first = lab.fetch()
    before = lab.commits()
    again = lab.fetch()

    assert first.state is FetchState.FETCHED, first.detail
    assert (again.state, again.revision) == (FetchState.UNCHANGED, first.revision), again.detail
    assert lab.commits() == before


def test_a_feed_switched_off_during_a_fetch_commits_nothing(lab):
    lab.upstream("a.yaml", {"id": "one"})

    class SwitchingOff(MadeUpType):
        def parse(self, path: str, text: str):
            lab.feed(enabled=False)
            return super().parse(path, text)

    lab.types = {NAME: SwitchingOff()}

    assert lab.fetch().state is FetchState.OFF
    assert lab.items() == []


def _forgejo(url: str) -> WritePosture:
    forge = ForgejoForge(api_base=url, owner="acme", repo="deploy")
    return WritePosture(environment="production", mode="team", forge=forge)


def _pull(number: int, state: str, head: str, base: str) -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "html_url": f"http://forge.example/pulls/{number}",
        "head": {"ref": head, "repo_id": 1},
        "base": {"ref": base, "repo_id": 1},
    }


def _reviewing(pulls: list[dict[str, Any]]) -> Callable[[BaseHTTPRequestHandler], None]:
    """A forge that answers lookups from *pulls* and adds each review opened to them."""

    def forge(handler: BaseHTTPRequestHandler) -> None:
        if handler.command == "GET":
            _answer_lookup(handler, pulls)
            return
        sent = json.loads(vars(handler)["body"])
        pulls.append(_pull(len(pulls) + 1, "open", sent["head"], sent["base"]))
        _reply(handler, 201, json.dumps(pulls[-1]).encode())

    return forge


def _answer_lookup(handler: BaseHTTPRequestHandler, pulls: list[dict[str, Any]]) -> None:
    """Answer as Forgejo does: the open list by page, or one of a branch pair in any state."""
    parts = urlsplit(handler.path)
    pair = unquote(parts.path).partition("/pulls/")[2]
    if not pair:
        asked = [pr for pr in pulls if pr["state"] == "open"]
        page = asked if "page=1" in parts.query else []
        _reply(handler, 200, json.dumps(page).encode())
        return
    held = [pr for pr in pulls if f"{pr['base']['ref']}/{pr['head']['ref']}" == pair]
    _reply(handler, 200 if held else 404, json.dumps(held[0] if held else {}).encode())


@pytest.mark.parametrize(
    ("state", "number"),
    [
        pytest.param(None, 1, id="none_open"),
        pytest.param("open", 7, id="one_open"),
        pytest.param("closed", 7, id="one_closed"),
    ],
)
def test_a_waiting_branch_gets_a_pull_request_only_where_it_never_had_one(
    lab, state: str | None, number: int | None
):
    pulls: list[dict[str, Any]] = []
    down = [True]

    def forge(handler: BaseHTTPRequestHandler) -> None:
        if handler.command == "GET":
            _answer_lookup(handler, pulls)
        elif down[0]:
            _reply(handler, 500, b'{"message": "down"}')
        else:
            pulls.append(_pull(1, "open", branch, "main"))
            _reply(handler, 201, json.dumps(pulls[-1]).encode())

    lab.upstream("a.yaml", {"id": "one"})
    with _serving(forge) as url:
        lab.posture = _forgejo(url)
        first = lab.fetch()
        branch = lab.fetch(dry_run=True).branch
        down[0] = False
        if state:
            pulls.append(_pull(7, state, branch, lab.crud.repo.branch))
        again = lab.fetch()

    assert first.state is FetchState.FAILED, first.detail
    assert first.detail == "the fetch failed: the forge at 127.0.0.1 answered HTTP 500"
    assert (again.state, again.branch) == (FetchState.WAITING, branch)
    assert again.pr_url == (number and f"http://forge.example/pulls/{number}")
    assert len(pulls) == 1


@pytest.mark.parametrize(
    ("closed", "title", "unread", "opened"),
    [
        pytest.param(True, "One", False, False, id="closed_same_change"),
        pytest.param(True, "One", True, False, id="closed_same_change_more_problems"),
        pytest.param(True, "Two", False, True, id="closed_another_change"),
        pytest.param(False, "Two", False, False, id="still_open"),
    ],
)
def test_a_closed_review_holds_up_only_the_change_it_carried(
    lab, closed: bool, title: str, unread: bool, opened: bool
):
    pulls: list[dict[str, Any]] = []
    lab.upstream("a.yaml", {"id": "one", "title": "One"})
    with _serving(_reviewing(pulls)) as url:
        lab.posture = _forgejo(url)
        first = lab.fetch()
        if closed:
            pulls[0]["state"] = "closed"
        # A comment moves the upstream revision and no item.
        (lab.source / "a.yaml").write_text(
            item_file({"id": "one", "title": title}) + "\n# again\n", encoding="utf-8"
        )
        if unread:
            (lab.source / "b.yaml").write_text("not: [", encoding="utf-8")
        again = lab.fetch()
        after = lab.fetch()

    assert first.state is FetchState.REVIEW, first.detail
    expected = FetchState.REVIEW if opened else FetchState.WAITING
    assert again.state is expected, again.detail
    assert (again.branch != first.branch) is opened
    assert len(pulls) == 1 + opened
    assert (after.state, after.branch) == (FetchState.WAITING, again.branch), after.detail


@pytest.mark.parametrize(
    ("file", "text"),
    [
        pytest.param("one", "not: [", id="item_not_yaml"),
        pytest.param("two", "", id="removed_item_put_back_empty"),
        pytest.param("_fetch", "- a list\n", id="record_no_mapping"),
    ],
)
def test_a_closed_review_whose_file_cannot_be_read_holds_nothing_up(lab, file: str, text: str):
    pulls: list[dict[str, Any]] = []
    lab.upstream("a.yaml", {"id": "one"}, {"id": "two"})
    lab.fetch()
    lab.upstream("a.yaml", {"id": "one", "title": "New name"})
    with _serving(_reviewing(pulls)) as url:
        lab.posture = _forgejo(url)
        first = lab.fetch()
        edit_branch(lab.remote, first.branch, f"config/catalogue/core/{file}.yaml", text)
        pulls[0]["state"] = "closed"
        # A comment moves the upstream revision, which names the next branch, and no item.
        with (lab.source / "a.yaml").open("a", encoding="utf-8") as upstream:
            upstream.write("\n# again\n")
        again = lab.fetch()

    assert first.state is FetchState.REVIEW, first.detail
    assert again.state is FetchState.REVIEW, again.detail
    assert again.branch != first.branch


@pytest.mark.parametrize("silent", [False, True], ids=["refused", "silent"])
def test_a_forge_that_fails_the_lookup_is_asked_for_no_second_review(lab, silent: bool):
    asked: list[str] = []
    lab.upstream("a.yaml", {"id": "one"})
    lab.posture = REVIEWED
    branch = lab.fetch().branch

    stalled = _Stalled()

    def forge(handler: BaseHTTPRequestHandler) -> None:
        asked.append(handler.command)
        if silent:
            stalled(handler)
        else:
            _reply(handler, 500, b'{"message": "down"}')

    with _serving(forge) as url:
        lab.posture = _forgejo(url)
        again = lab.fetch()
        outlasted = stalled.outlasted
        stalled.let_go.set()

    assert (again.state, again.branch) == (FetchState.WAITING, branch), again.detail
    assert again.pr_url is None
    assert set(asked) == {"GET"}
    assert not outlasted


def test_a_reviewed_fetch_waits_on_its_branch(lab):
    lab.upstream("a.yaml", {"id": "one"})
    lab.posture = REVIEWED

    first = lab.fetch()

    assert first.state is FetchState.REVIEW, first.detail
    assert remote_files(lab.remote, _CATALOGUE) == set()
    pushed = remote_files(lab.remote, _CATALOGUE, branch=first.branch)
    assert "config/catalogue/core/one.yaml" in pushed
    again = lab.fetch()
    assert (again.state, again.branch) == (FetchState.WAITING, first.branch)

    porcelain.branch_delete(str(lab.remote), first.branch)

    assert lab.waiting() is None
    assert lab.fetch().state is FetchState.REVIEW


@pytest.mark.parametrize("reached", [True, False], ids=["remote_reached", "remote_gone"])
def test_the_page_of_a_feed_shows_its_review_while_another_write_runs(lab, reached: bool):
    lab.upstream("a.yaml", {"id": "one"})
    lab.posture = REVIEWED
    branch = lab.fetch().branch
    if not reached:
        lab.remote.rename(lab.remote.with_name("gone.git"))

    with ThreadPoolExecutor(1) as pool, lab.crud.repo._write_lock:
        found = pool.submit(lab.waiting).result(timeout=60)

    assert found is not None
    assert found[0] == branch


@pytest.mark.parametrize(
    ("state", "shown"),
    [
        pytest.param("open", True, id="open"),
        pytest.param("closed", False, id="closed"),
        pytest.param(None, True, id="forge_silent"),
    ],
)
def test_the_page_of_a_feed_leaves_out_a_review_known_to_be_closed(
    lab, state: str | None, shown: bool
):
    pulls: list[dict[str, Any]] = []
    lab.upstream("a.yaml", {"id": "one"})
    lab.posture = REVIEWED
    branch = lab.fetch().branch
    if state is not None:
        pulls.append(_pull(1, state, branch, lab.crud.repo.branch))

    stalled = _Stalled()

    def forge(handler: BaseHTTPRequestHandler) -> None:
        if state is None:
            stalled(handler)
        else:
            _answer_lookup(handler, pulls)

    with _serving(forge) as url:
        lab.posture = _forgejo(url)
        found = lab.waiting()
        outlasted = stalled.outlasted
        stalled.let_go.set()

    assert (found and found[0]) == (branch if shown else None)
    assert not outlasted


def _merge_an_older_line(remote: Path, branch: str, start: ObjectID) -> None:
    """Merge into *branch* a line cut at *start*, leaving the branch's files as they are."""
    ref = Ref(f"refs/heads/{branch}".encode())
    with Repo(str(remote)) as repo:
        old, main = repo[start], repo[repo.refs[ref]]
        assert isinstance(old, Commit)
        assert isinstance(main, Commit)
        side = _commit_of(repo, old.tree, [start])
        repo.refs[ref] = _commit_of(repo, main.tree, [main.id, side])


def _commit_of(repo: Repo, tree: ObjectID, parents: list[ObjectID]) -> ObjectID:
    commit = Commit()
    commit.tree = tree
    commit.parents = parents
    commit.author = commit.committer = b"t <t@t>"
    commit.author_time = commit.commit_time = int(time.time())
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = b"older line"
    repo.object_store.add_object(commit)
    return commit.id


def test_a_review_that_only_removes_is_waited_on_until_main_takes_it(lab):
    with Repo(str(lab.remote)) as repo:
        start = repo.head()
    lab.upstream("a.yaml", {"id": "one"}, {"id": "two"})
    lab.fetch()
    lab.put("rule_choices", "core/two", {"edit": "reads: []"})
    lab.upstream("a.yaml", {"id": "one"})
    lab.fetch()
    kept = lab.crud.get("catalogue", "core/two")
    lab.delete("rule_choices", "core/two")
    lab.posture = REVIEWED

    first = lab.fetch()
    again = lab.fetch()

    assert first.state is FetchState.REVIEW, first.detail
    assert (again.state, again.branch) == (FetchState.WAITING, first.branch), again.detail

    # A line that never had the file has not removed it.
    _merge_an_older_line(lab.remote, lab.crud.repo.branch, start)
    lab.crud.repo.refresh()
    assert lab.waiting() is not None

    lab.posture = DIRECT
    lab.fetch()
    lab.put("catalogue", "core/two", kept)

    assert lab.waiting() is None


def test_a_review_waits_though_a_later_named_branch_is_merged(lab):
    lab.upstream("a.yaml", {"id": "one"})
    lab.posture = REVIEWED
    first = lab.fetch()
    later = f"{first.branch.rpartition('/')[0]}/99999999999999-merged"
    porcelain.branch_create(str(lab.remote), later)

    again = lab.fetch()

    assert (again.state, again.branch) == (FetchState.WAITING, first.branch), again.detail


def test_a_squashed_review_branch_left_behind_holds_nothing_up(lab):
    lab.upstream("a.yaml", {"id": "one"})
    lab.posture = REVIEWED
    assert lab.fetch().state is FetchState.REVIEW
    # The same files on main in a commit of their own, then changed again, as a squash leaves.
    lab.posture = DIRECT
    lab.fetch()
    lab.upstream("a.yaml", {"id": "one", "title": "New name"})
    lab.fetch()
    lab.upstream("a.yaml", {"id": "one", "title": "Another"})
    lab.posture = REVIEWED

    result = lab.fetch()

    assert result.state is FetchState.REVIEW, result.detail


def test_a_catalogue_that_moves_under_a_fetch_is_read_again(lab):
    lab.upstream("a.yaml", {"id": "one"})

    class Moving(MadeUpType):
        def parse(self, path: str, text: str):
            if not lab.items():
                doc = {"id": "mine", "title": "m", "body": "reads: []", "path": "z.yaml"}
                lab.put("catalogue", "core/mine", doc)
            return super().parse(path, text)

    lab.types = {NAME: Moving()}

    result = lab.fetch()

    assert result.state is FetchState.FETCHED, result.detail
    # The item stored mid-fetch isn't upstream's, so the second look removes it.
    assert lab.items() == ["core/one"]


def test_an_item_kept_for_an_edit_goes_once_the_edit_does(lab):
    lab.upstream("a.yaml", {"id": "one"}, {"id": "two"})
    lab.fetch()
    lab.put("rule_choices", "core/two", {"edit": "reads: []"})
    lab.upstream("a.yaml", {"id": "one"})

    assert lab.fetch().state is FetchState.FETCHED
    assert lab.crud.get("catalogue", "core/two")["dropped"] is True
    assert lab.fetch().state is FetchState.UNCHANGED

    lab.delete("rule_choices", "core/two")

    assert lab.fetch().state is FetchState.FETCHED
    assert lab.items() == ["core/one"]


def test_a_fetcher_records_each_fetch_and_waits_its_interval(lab):
    lab.upstream("a.yaml", {"id": "one"})
    commits: list[int] = []
    fetcher = FeedFetcher(lab.deps, retry_seconds=60, on_commit=lambda: commits.append(1))

    assert fetcher.fetch("core").state is FetchState.FETCHED
    tried = fetcher.last("core")

    assert tried is not None
    assert commits == [1]
    every = Feed.model_validate(lab.crud.get("feeds", "core")).every_seconds
    due = tried.at + timedelta(seconds=every)
    assert fetcher.due(now=due - timedelta(microseconds=1)) == []
    assert fetcher.due(now=due) == ["core"]


def test_a_busy_feed_is_tried_again_soon(lab):
    lab.held = None
    fetcher = FeedFetcher(lab.deps, retry_seconds=60)

    assert fetcher.fetch("core").state is FetchState.BUSY
    tried = fetcher.last("core")
    assert tried is not None
    at = tried.at

    assert fetcher.due(now=at + timedelta(seconds=61)) == ["core"]


@pytest.mark.parametrize("change", ["moved", "deleted"])
def test_what_was_tried_goes_with_the_feed_and_its_upstream(lab, change: str):
    lab.upstream("a.yaml", {"id": "one"})
    fetcher = FeedFetcher(lab.deps, retry_seconds=60)
    fetcher.fetch("core")
    tried = fetcher.last("core")
    assert tried is not None
    at = tried.at

    if change == "moved":
        lab.feed(subdir="elsewhere")
        assert fetcher.due(now=at) == ["core"]
    else:
        lab.delete("feeds", "core")
        assert fetcher.due(now=at) == []

    assert fetcher.last("core") is None


def test_one_feed_with_no_due_time_leaves_the_others_due(lab):
    lab.upstream("a.yaml", {"id": "one"})
    fetcher = FeedFetcher(lab.deps, retry_seconds=60)
    fetcher.fetch("core")
    lab.put("feeds", "other", {"type": NAME, "from": "files", "location": "upstream"})

    # A naive time can't be compared with the fetched feed's, and the new one needs none.
    assert fetcher.due(now=datetime.now()) == ["other"]


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        pytest.param({"every": "367d"}, "366 days", id="too_seldom"),
        pytest.param({"every": "366d"}, "", id="a_year_and_a_day"),
        pytest.param({"location": "https://u:hunter2@host.example/r"}, "user", id="userinfo"),
        pytest.param({"location": "https://u@host.example/r"}, "user", id="username"),
        pytest.param(
            {"location": "https://name:pa55/w0rd@host.example/x"}, "port", id="port_in_words"
        ),
        pytest.param({"location": "https://host.example:99999/r"}, "port", id="port_too_high"),
        pytest.param({"location": "https://[pa55/host.example"}, "isn't a URL", id="no_url"),
        pytest.param(
            {"location": "https://n:pa55\u2100@host.example/r"}, "isn't a URL", id="no_plain_host"
        ),
        *(
            pytest.param({"from": kind, "location": f"https://a.example{mark}.b/r"}, "backslash")
            for kind in ("git", "valhalla")
            for mark in ("\\", " ", "\t", "\n", "\x00", "\x7f", "\x85", "\xa0")
        ),
        pytest.param({"from": "files", "location": "my rules"}, "", id="a_directory"),
    ],
)
def test_a_feed_that_cannot_be_scheduled_or_holds_a_credential_is_refused(fields, says):
    doc = {"type": NAME, "from": "git", "location": "https://host.example/r.git"} | fields

    if not says:
        Feed.model_validate(doc)
        return
    with pytest.raises(ValidationError, match=says) as refused:
        Feed.model_validate(doc)
    assert not {"hunter2", "pa55", "host.example"} & set(re.findall(r"[\w.]+", str(refused.value)))


@pytest.mark.parametrize(
    ("kind", "written", "read"),
    [
        pytest.param("git", "HTTPS://Host.example/R.git", "https://Host.example/R.git", id="case"),
        pytest.param("git", " https://a.example/r.git\n", "https://a.example/r.git", id="space"),
        pytest.param("files", "Rules://Current", "Rules://Current", id="a_directory"),
    ],
)
def test_a_location_has_one_spelling(kind: str, written: str, read: str):
    feed = Feed.model_validate({"type": NAME, "from": kind, "location": written})

    assert feed.location == read


@pytest.mark.parametrize(
    ("seconds", "lost", "held"),
    [
        pytest.param(None, False, True, id="unheld"),
        pytest.param(60, False, True, id="renewed"),
        pytest.param(0.01, False, False, id="lapsed"),
        pytest.param(60, True, False, id="lost"),
    ],
)
def test_a_lease_not_renewed_within_its_length_stops_the_write(seconds, lost, held):
    lease = Held(seconds)
    if lost:
        lease.lost.set()
    time.sleep(0.02)

    if held:
        lease.check()
        return
    with pytest.raises(LeaseLostError):
        lease.check()


class _Renewals:
    """A lock whose renewals answer in turn, ending the renewing loop after the last."""

    def __init__(self, stop: threading.Event, answers: list[bool | Exception]) -> None:
        self.stop, self.answers = stop, list(answers)

    def renew(self) -> bool:
        answer = self.answers.pop(0)
        if not self.answers:
            self.stop.set()
        if isinstance(answer, Exception):
            raise answer
        return answer


_BLIP = SchemaLockError("could not write the schema lock")


@pytest.mark.parametrize(
    ("age", "answers", "lost", "unasked"),
    [
        pytest.param(0, [_BLIP, True], False, 0, id="a_failure_is_tried_again"),
        pytest.param(0, [False, True], True, 1, id="taken_by_another"),
        pytest.param(61, [_BLIP, True], True, 1, id="failing_past_its_length"),
        pytest.param(61, [True, True], True, 1, id="renewed_after_it_ran_out"),
    ],
)
def test_a_lease_is_renewed_again_while_it_has_time_left(age, answers, lost, unasked):
    lease, stop = Held(60), threading.Event()
    lease.renewed_at -= age
    lock = _Renewals(stop, answers)

    _renew(cast(SchemaLock, lock), lease, 0.001, stop)

    assert (lease.lost.is_set(), len(lock.answers)) == (lost, unasked)


def test_a_fetcher_turns_an_unexpected_failure_into_a_failed_fetch():
    def broken() -> FetchDeps:
        raise ConnectionError("password=hunter2")

    result = FeedFetcher(broken, retry_seconds=60).fetch("core")

    said = "the fetch failed: it closed the connection without a full answer"
    assert (result.state, result.detail) == (FetchState.FAILED, said)


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A repository holding rules, a link out of it, an oversize file and other files."""
    path = tmp_path / "origin"
    path.mkdir()
    porcelain.init(str(path)).close()
    (path / "rules").mkdir()
    (path / "rules" / "a.yaml").write_text("a: 1\n", encoding="utf-8")
    (path / "rules" / "big.yaml").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (path / "rules" / "binary.yaml").write_bytes(b"\xff\xfe")
    (path / "rules" / "notes.txt").write_text("no", encoding="utf-8")
    os.symlink("/etc/hostname", path / "rules" / "link.yaml")
    (path / "other.yaml").write_text("b: 2\n", encoding="utf-8")
    porcelain.add(str(path), paths=None)
    porcelain.commit(str(path), message=b"rules", author=b"t <t@t>", committer=b"t <t@t>")
    return path


def _git(
    origin: Path,
    work: Path,
    *,
    branch: str = "",
    subdir: str = "rules",
    known=None,
    bounds: Bounds = ROOMY,
):
    head = porcelain.active_branch(str(origin)).decode()
    return read_git(
        str(origin),
        branch or head,
        subdir,
        (".yaml",),
        work=work,
        known=known,
        bounds=bounds,
    )


def test_git_gives_the_regular_files_of_one_revision(origin, tmp_path):
    found = _git(origin, tmp_path / "work")

    assert found is not None
    assert [file.path for file in found.files] == ["rules/a.yaml"]
    assert sorted(found.skipped) == ["rules/big.yaml", "rules/binary.yaml"]
    assert _git(origin, tmp_path / "work", known=found.revision) is None
    assert list((tmp_path / "work").iterdir()) == []


def test_a_fetch_removes_no_scratch_but_its_own(origin, tmp_path):
    other = tmp_path / "work" / "another-attempt"
    other.mkdir(parents=True)

    assert _git(origin, tmp_path / "work") is not None

    assert list((tmp_path / "work").iterdir()) == [other]


@pytest.mark.parametrize(
    ("kwargs", "says"),
    [
        pytest.param({"branch": "nope"}, "no branch", id="branch"),
        pytest.param({"subdir": "nope"}, "no directory", id="directory"),
        pytest.param({"subdir": "other.yaml"}, "isn't a directory", id="file"),
    ],
)
def test_git_reads_nothing_it_cannot_read_whole(origin, tmp_path, kwargs, says):
    with pytest.raises(UpstreamError, match=says):
        _git(origin, tmp_path / "work", **kwargs)


def _repository(path: Path, files: dict[str, bytes]) -> Path:
    path.mkdir()
    porcelain.init(str(path)).close()
    for name, data in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_bytes(data)
    porcelain.add(str(path), paths=None)
    porcelain.commit(str(path), message=b"rules", author=b"t <t@t>", committer=b"t <t@t>")
    return path


# Each compresses to a few KiB, so only what it inflates to can stop it.
_PAST_BOUNDS = [
    pytest.param(
        lambda: {"a.yaml": b"x" * (8 * MIB)}, Bounds(32 * MIB, 100), "object over", id="one_object"
    ),
    pytest.param(
        lambda: {f"{at}.yaml": bytes([at]) * (MIB - 1) for at in range(9)},
        Bounds(8 * MIB, 100),
        "repository is over",
        id="all_objects",
    ),
    pytest.param(
        lambda: {f"{at}.yaml": b"a: %d\n" % at for at in range(400)},
        Bounds(32 * MIB, 100),
        "objects, over",
        id="object_count",
    ),
    pytest.param(
        lambda: {f"{at}.yaml": b"a: 1\n" for at in range(101)},
        Bounds(32 * MIB, 100),
        "files and directories",
        id="names",
    ),
    pytest.param(
        lambda: {f"{at}.yaml": b"x" * MIB for at in range(9)},
        Bounds(8 * MIB, 100),
        "files come to",
        id="one_object_under_many_names",
    ),
]


@pytest.mark.parametrize(("files", "bounds", "says"), _PAST_BOUNDS)
def test_a_repository_past_the_bounds_is_not_read(tmp_path, files, bounds, says):
    origin = _repository(tmp_path / "origin", files())

    with pytest.raises(UpstreamError, match=says):
        _git(origin, tmp_path / "work", subdir="", bounds=bounds)

    assert list((tmp_path / "work").iterdir()) == []


def test_a_delta_offset_that_never_ends_is_refused():
    # One object, an offset delta of one byte, whose offset runs on.
    pack = b"PACK" + struct.pack(">LL", 2, 1) + b"\x61" + b"\x80" * 100

    with pytest.raises(PackTooLargeError, match="offset"):
        check_pack(io.BytesIO(pack), most_bytes=MIB, most_object=MIB, most_objects=10)


def test_git_fetches_the_tip_without_its_history(tmp_path):
    origin = _repository(tmp_path / "origin", {"a.yaml": os.urandom(3 * MIB)})
    (origin / "a.yaml").write_bytes(b"a: 1\n")
    porcelain.add(str(origin), paths=None)
    porcelain.commit(str(origin), message=b"small", author=b"t <t@t>", committer=b"t <t@t>")

    found = _git(origin, tmp_path / "work", subdir="", bounds=Bounds(MIB, 100))

    assert found is not None
    assert [file.text for file in found.files] == ["a: 1\n"]


@pytest.mark.parametrize(
    ("files", "bounds", "says"),
    [
        pytest.param(
            {f"{at}.yaml": b"a: 1\n" for at in range(11)},
            Bounds(MIB, 10),
            "files and directories",
            id="names",
        ),
        pytest.param(
            {f"{at}.yaml": b"x" * 400 for at in range(3)},
            Bounds(1000, 10),
            "files come to",
            id="bytes",
        ),
    ],
)
def test_a_directory_past_the_bounds_is_not_read(tmp_path, files, bounds, says):
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)

    with pytest.raises(UpstreamError, match=says):
        read_directory(tmp_path, "", (".yaml",), known=None, bounds=bounds)


@pytest.mark.parametrize(
    ("host", "reached"),
    [pytest.param("1.1.1.1", False, id="off_the_list"), pytest.param("8.8.8.8", True, id="on_it")],
)
def test_a_feed_reaches_only_the_hosts_allowed(host: str, reached: bool):
    settings = DFESettings(env="dev", feeds={"allowed_hosts": ["8.8.8.8"]})
    feed = Feed.model_validate({"type": NAME, "from": "git", "location": f"https://{host}/r.git"})

    if reached:
        check_reach(feed, settings)
        return
    with pytest.raises(BlockedUrlError):
        check_reach(feed, settings)


@contextmanager
def _serving(answer: Callable[[BaseHTTPRequestHandler], None]) -> Generator[str]:
    """A local HTTP server that answers every request with *answer*."""

    class Answer(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.body = self.rfile.read(int(self.headers.get("content-length", 0)))
            with contextlib.suppress(ConnectionError):
                answer(self)

        do_GET = do_POST = do_CONNECT = _answer  # noqa: N815 - the names http.server calls

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _reply(handler: BaseHTTPRequestHandler, status: int, body: bytes = b"", **headers: str) -> None:
    handler.send_response(status)
    handler.send_header("content-length", str(len(body)))
    for name, value in headers.items():
        handler.send_header(name.replace("_", "-"), value)
    handler.end_headers()
    handler.wfile.write(body)


def _valhalla(body: bytes, encoding: str | None = None):
    extra = {"content_encoding": encoding} if encoding else {}
    return _serving(lambda handler: _reply(handler, 200, body, **extra))


class _Stalled:
    """An answer that never completes until let go, saying nothing or a byte at a time."""

    def __init__(self, *, trickles: bool = False) -> None:
        self.trickles = trickles
        self.let_go = threading.Event()
        # Set where the client waited the whole hang guard out.
        self.outlasted = False

    def __call__(self, handler: BaseHTTPRequestHandler) -> None:
        if self.trickles:
            handler.send_response(200)
            handler.send_header("content-type", "application/x-git-upload-pack-advertisement")
            handler.send_header("content-length", "1000")
            handler.end_headers()
        for _ in range(300):
            if self.let_go.wait(0.2):
                return
            if self.trickles:
                handler.wfile.write(b"f")
                handler.wfile.flush()
        self.outlasted = True


@pytest.mark.parametrize("trickles", [False, True], ids=["silent", "trickle"])
@pytest.mark.parametrize("reader", ["git", "valhalla"])
async def test_a_stalled_server_ends_the_fetch_at_its_deadline(
    tmp_path: Path, trickles: bool, reader: str
):
    stalled = _Stalled(trickles=trickles)
    with _serving(stalled) as url:
        with pytest.raises(UpstreamError, match="took over 1 seconds"):
            if reader == "valhalla":
                await read_valhalla(url, ".yaml", known=None, bounds=ROOMY, deadline=Deadline(1))
            else:
                await asyncio.to_thread(
                    read_git,
                    url,
                    "main",
                    "",
                    (".yaml",),
                    work=tmp_path / "work",
                    known=None,
                    bounds=ROOMY,
                    deadline=Deadline(1),
                )
        outlasted = stalled.outlasted
        stalled.let_go.set()

    assert not outlasted


def _through(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """Send every request to *url* as its proxy, or straight to its host where it is empty."""
    for name in ("all_proxy", "no_proxy", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    if url:
        monkeypatch.setenv("http_proxy", url)
        monkeypatch.setenv("https_proxy", url)


def test_a_stalled_feed_fails_and_the_next_one_is_fetched(lab, monkeypatch: pytest.MonkeyPatch):
    usual = lab.settings.feeds.fetch_seconds
    lab.settings.feeds.fetch_seconds = 1
    lab.settings.feeds.allowed_hosts = []
    lab.upstream("a.yaml", {"id": "one"})
    silent = _Stalled()
    with _serving(silent) as url:
        _through(monkeypatch, url)
        where = "http://feed.invalid/r.git"
        lab.put("feeds", "aaa", {"type": NAME, "from": "git", "location": where})
        fetcher = FeedFetcher(lab.deps, retry_seconds=60)
        stalled = fetch_feed(lab.deps(), "aaa", actor="tester")
        silent.let_go.set()
    # The short limit is the stalled feed's: this one does real git work.
    lab.settings.feeds.fetch_seconds = usual
    after = fetcher.fetch("core")

    assert (stalled.state, stalled.detail) == (FetchState.FAILED, "the fetch took over 1 seconds")
    assert after.state is FetchState.FETCHED, after.detail


def _redirecting(to: str, then: Callable[[BaseHTTPRequestHandler], None]):
    """Answer a path under /moved/ by the path without it, and 302 every other to *to*."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        if handler.path.startswith("/moved/"):
            then(handler)
        else:
            _reply(handler, 302, b"gone", location=to.format(path=handler.path))

    return _serving(answer)


@pytest.mark.parametrize(
    ("asked", "target", "taken"),
    [
        pytest.param("http://a.example/r", "https://a.example/r", True, id="up_to_https"),
        pytest.param("http://a.example:80/r", "https://a.example:443/r", True, id="ports_written"),
        pytest.param("https://a.example/r", "https://a.example:443/s", True, id="default_written"),
        pytest.param("http://a.example/r", "https://b.example/r", False, id="up_on_another_host"),
        pytest.param("https://a.example/r", "http://a.example/r", False, id="down_from_https"),
        pytest.param("http://a.example/r", "https://a.example:8443/r", False, id="up_to_a_port"),
        pytest.param("http://a.example:8080/r", "https://a.example/r", False, id="up_from_a_port"),
        pytest.param("https://a.example/r", "https://a.example:8443/r", False, id="another_port"),
        pytest.param("https://a.example/r", "https://a.example:0/r", False, id="port_zero"),
        pytest.param("http://a.example/r", "http://b.example\\@a.example/r", False, id="backslash"),
        pytest.param("https://a.example/r", "https://a.example:x/r", False, id="no_port_at_all"),
    ],
)
def test_a_feed_s_redirect_stays_on_its_own_address(asked: str, target: str, taken: bool):
    if taken:
        _same_place(asked, target)
        return
    with pytest.raises(UpstreamError, match="isn't followed"):
        _same_place(asked, target)


@pytest.mark.parametrize(
    ("location", "taken"),
    [
        pytest.param("/moved{path}", True, id="same_host"),
        pytest.param("http://127.0.0.2:9/moved{path}", False, id="another_host"),
        pytest.param("http://127.0.0.1:9/moved{path}", False, id="another_port"),
        pytest.param("file:///etc/passwd", False, id="another_scheme"),
        pytest.param("/moved\\{path}", False, id="a_backslash"),
        pytest.param("/moved {path}", False, id="a_space"),
    ],
)
async def test_a_valhalla_feed_s_redirect_stays_on_its_own_address(location: str, taken: bool):
    with _redirecting(location, lambda handler: _reply(handler, 200, _RULES)) as url:
        if not taken:
            with pytest.raises(UpstreamError, match="redirects to another address"):
                await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)
            return
        found = await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)
        with pytest.raises(UpstreamError, match=r"over .* bytes"):
            await read_valhalla(url, ".yaml", known=None, bounds=Bounds(len(_RULES), 10))

    assert found is not None
    assert [file.path for file in found.files] == ["one.yaml", "two.yaml"]


@pytest.mark.parametrize(
    ("scheme", "location", "taken"),
    [
        pytest.param("http", "{server}/moved{path}", True, id="same_host"),
        pytest.param("http", "http://127.0.0.2:9{path}", False, id="another_host"),
        pytest.param("HTTP", "http://127.0.0.2:9{path}", False, id="another_host_upper_case"),
        pytest.param("http", "http://127.0.0.1:9{path}", False, id="another_port"),
    ],
)
def test_a_git_feed_s_redirect_stays_on_its_own_address(
    origin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
    location: str,
    taken: bool,
):
    for name in ("http_proxy", "all_proxy", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    git = make_wsgi_chain(DictBackend({"/": Repo(str(origin))}))

    def app(environ: dict[str, Any], start_response: Any) -> Any:
        path = environ["PATH_INFO"]
        if path.startswith("/moved/"):
            environ["PATH_INFO"] = path.removeprefix("/moved")
            return git(environ, start_response)
        where = location.format(
            server=f"http://{environ['HTTP_HOST']}",
            path=f"{path}?{environ['QUERY_STRING']}",
        )
        start_response("302 Found", [("Location", where), ("Content-Length", "0")])
        return [b""]

    server = make_server("127.0.0.1", 0, app, handler_class=_Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    branch = porcelain.active_branch(str(origin)).decode()

    def read() -> Any:
        return read_git(
            f"{scheme}://127.0.0.1:{server.server_port}/",
            branch,
            "rules",
            (".yaml",),
            work=tmp_path / "work",
            known=None,
            bounds=ROOMY,
        )

    try:
        if not taken:
            with pytest.raises(UpstreamError, match="redirects to another address"):
                read()
            return
        found = read()
    finally:
        server.shutdown()
        server.server_close()

    assert [file.path for file in found.files] == ["rules/a.yaml"]


def _rule(rule_id: str, **fields: Any) -> dict[str, Any]:
    return {"id": rule_id, "detection": {"s": {"a": "b"}, "condition": "s"}, **fields}


_RULES = json.dumps({"rules": [_rule("one"), _rule("two")]}).encode()


@pytest.mark.parametrize(
    ("body", "encoding", "bounds", "says"),
    [
        pytest.param(gzip.compress(_RULES), "gzip", ROOMY, "compressed", id="compressed"),
        pytest.param(_RULES, None, Bounds(10, 100), "over 10 bytes", id="bytes"),
        pytest.param(_RULES, None, Bounds(MIB, 1), "over 1 rules", id="rules"),
        pytest.param(b'{"error": "busy"}', None, ROOMY, "set of rules", id="error"),
        pytest.param(b'{"rules": []}', None, ROOMY, "set of rules", id="empty"),
        pytest.param(b'[{"id": "one"}]', None, ROOMY, "set of rules", id="bare_list"),
        pytest.param(b'{"rules": [{"id": "one"}, null]}', None, ROOMY, "isn't a rule", id="null"),
        pytest.param(b'{"rules": [{"error": "x"}]}', None, ROOMY, "isn't a rule", id="other"),
        pytest.param(b'{"rules": [{"title": "x"}]}', None, ROOMY, "isn't a rule", id="title"),
    ],
)
async def test_an_answer_from_valhalla_past_the_bounds_is_not_read(body, encoding, bounds, says):
    with _valhalla(body, encoding) as url:
        with pytest.raises(UpstreamError, match=says):
            await read_valhalla(url, ".yaml", known=None, bounds=bounds)


async def test_valhalla_gives_one_file_a_rule():
    with _valhalla(_RULES) as url:
        found = await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)

    assert found is not None
    assert [file.path for file in found.files] == ["one.yaml", "two.yaml"]


async def test_a_valhalla_rule_s_file_name_is_printable():
    body = json.dumps({"rules": [_rule("a\x85b")]}).encode()
    with _valhalla(body) as url:
        found = await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)

    assert found is not None
    assert [file.path for file in found.files] == ["a\\x85b.yaml"]


async def test_a_valhalla_rule_keeps_its_strings_and_the_one_file_limit():
    text = _rule("one", title="on", description="1:23", author="a\u2028b\x7fc")
    big = _rule("big", title="x" * MAX_FILE_BYTES)
    body = json.dumps({"rules": [text, big]}).encode()
    with _valhalla(body) as url:
        found = await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)

    assert found is not None
    assert [yaml.safe_load(file.text) for file in found.files] == [text]
    assert list(found.skipped) == ["big.yaml"]


async def test_a_valhalla_rule_that_cannot_be_read_is_left_out():
    deep: Any = "x"
    for _ in range(60):
        deep = [deep]
    rules = [_rule("one"), _rule("deep", title=deep), {"id": "bare"}]
    body = json.dumps({"rules": rules}).encode()
    with _valhalla(body) as url:
        found = await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)

    assert found is not None
    assert [file.path for file in found.files] == ["one.yaml"]
    assert list(found.skipped) == ["deep.yaml", "bare.yaml"]


@contextmanager
def _nobody_listens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[str]:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{taken.getsockname()[1]}"


def _at(url: str) -> Callable[..., Any]:
    return lambda tmp_path, monkeypatch: contextlib.nullcontext(url)


def _served(answer: Callable[[BaseHTTPRequestHandler], None]) -> Callable[..., Any]:
    return lambda tmp_path, monkeypatch: _serving(answer)


def _status(status: int, body: bytes = b"", **headers: str) -> Callable[..., Any]:
    return _served(lambda handler: _reply(handler, status, body, **headers))


def _hang_up(handler: BaseHTTPRequestHandler) -> None:
    handler.close_connection = True


@contextmanager
def _silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[str]:
    monkeypatch.setattr(upstream, "_IDLE_SECONDS", 1)
    stalled = _Stalled()
    with _serving(stalled) as url:
        try:
            yield url
        finally:
            stalled.let_go.set()


@contextmanager
def _plain_as_tls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[str]:
    with _serving(_hang_up) as url:
        yield url.replace("http:", "https:")


@contextmanager
def _untrusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[str]:
    porcelain.init(str(tmp_path / "source")).close()
    (tmp_path / "pki").mkdir()
    with https_git_server(tmp_path / "source", tmp_path / "pki", monkeypatch, p256=False) as url:
        monkeypatch.delenv("SSL_CERT_FILE")
        yield url


@contextmanager
def _two_addresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[str]:
    look_up = socket.getaddrinfo

    def both(host: Any, *args: Any, **kwargs: Any) -> list[Any]:
        if host not in ("two.invalid", b"two.invalid"):
            return look_up(host, *args, **kwargs)
        return [
            *look_up("127.0.0.1", *args, **kwargs),
            *look_up("127.0.0.2", *args, **kwargs),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", both)
    with socket.socket() as taken:
        taken.bind(("", 0))  # every address, so nothing else listens there
        yield f"http://two.invalid:{taken.getsockname()[1]}"


def _inflates(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The size of each piece urllib3 inflates from here on."""
    made: list[int] = []
    decode = HTTPResponse._decode

    def counted(self: HTTPResponse, *args: Any, **kwargs: Any) -> bytes:
        data = decode(self, *args, **kwargs)
        made.append(len(data))
        return data

    monkeypatch.setattr(HTTPResponse, "_decode", counted)
    return made


_ADVERTISED = "application/x-git-upload-pack-advertisement"


@pytest.mark.parametrize(
    ("status", "headers", "asked", "says"),
    [
        pytest.param(200, {"content_type": "text/plain"}, 1, "isn't git", id="another_protocol"),
        pytest.param(200, {}, 1, "isn't git", id="no_content_type"),
        pytest.param(302, {"location": "/again"}, 6, "redirects more than", id="redirect"),
        pytest.param(200, {"content_type": _ADVERTISED}, 1, "isn't git", id="smart"),
    ],
)
def test_a_git_answer_is_inflated_no_further_than_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status, headers, asked, says
):
    most = 64 * 1024
    body = gzip.compress(bytes(64 * most))
    paths: list[str] = []

    def answer(handler: BaseHTTPRequestHandler) -> None:
        paths.append(handler.path)
        _reply(handler, status, body, content_encoding="gzip", **headers)

    made = _inflates(monkeypatch)
    with _serving(answer) as url, pytest.raises(UpstreamError, match=says):
        read_git(
            f"{url}/r", "main", "", (".yml",), work=tmp_path, known=None, bounds=Bounds(most, 9)
        )

    assert len(paths) == asked
    assert sum(made) <= most


@pytest.mark.parametrize("asked", [None, -1, 1 << 30])
def test_a_read_of_any_size_stops_past_the_bound(monkeypatch: pytest.MonkeyPatch, asked):
    most = 64 * 1024
    made = _inflates(monkeypatch)
    body = gzip.compress(bytes(64 * most))

    def answer(handler: BaseHTTPRequestHandler) -> None:
        _reply(handler, 200, body, content_encoding="gzip", content_type=_ADVERTISED)

    with _serving(answer) as url, PoolManager() as manager:
        _hold_replies(manager, most, Deadline())
        reply = manager.request("GET", url, preload_content=False)
        with pytest.raises(UpstreamError, match=f"over {most} bytes"):
            reply.read(asked)

    assert sum(made) <= most + 1


def _git_says(words: str) -> Callable[..., Any]:
    """A git server that answers the listing of its refs with an error of its own."""

    def packet(line: str) -> str:
        return f"{len(line.encode()) + 4:04x}{line}"

    body = packet("# service=git-upload-pack\n") + "0000" + packet(f"ERR {words}\n")
    kind = "application/x-git-upload-pack-advertisement"
    return _status(200, body.encode(), content_type=kind)


_UNNAMED = "its name doesn't resolve"
_FROM = "couldn't fetch from 127.0.0.1: "
_NOT_A_SET = "Valhalla answered with something that isn't a set of rules"


@pytest.mark.parametrize(
    ("reader", "server", "says"),
    [
        pytest.param(
            "git",
            _at("https://bob:hunter2@git.invalid/r.git"),
            f"couldn't fetch from git.invalid: {_UNNAMED}",
            id="password",
        ),
        pytest.param(
            "valhalla",
            _at("https://bob:hunter2@git.invalid"),
            f"couldn't fetch from git.invalid: {_UNNAMED}",
            id="password_valhalla",
        ),
        pytest.param(
            "valhalla",
            _at("https://bob:pa55/w0rd@git.invalid"),
            "couldn't fetch from the repository: an unexpected InvalidURL",
            id="slash_in_password",
        ),
        pytest.param(
            "git",
            _at("https://hunter.invalid/2@git.invalid/r.git"),
            f"couldn't fetch from the repository: {_UNNAMED}",
            id="slash_in_token",
        ),
        pytest.param("git", _nobody_listens, f"{_FROM}the connection was refused", id="refused"),
        pytest.param(
            "valhalla",
            _nobody_listens,
            f"{_FROM}the connection was refused",
            id="refused_valhalla",
        ),
        pytest.param(
            "valhalla",
            _two_addresses,
            "couldn't fetch from two.invalid: the connection was refused",
            id="refused_at_every_address",
        ),
        pytest.param(
            "git",
            _served(_hang_up),
            f"{_FROM}it closed the connection without a full answer",
            id="dropped",
        ),
        pytest.param(
            "valhalla",
            _served(_hang_up),
            f"{_FROM}it closed the connection without a full answer",
            id="dropped_valhalla",
        ),
        pytest.param("git", _plain_as_tls, f"{_FROM}the TLS handshake failed", id="not_tls"),
        pytest.param(
            "git",
            _untrusted,
            f"{_FROM}its certificate isn't trusted (its issuer isn't known)",
            id="untrusted",
        ),
        pytest.param("git", _status(403), f"{_FROM}it answered HTTP 403", id="403"),
        pytest.param(
            "git",
            _status(404),
            f"{_FROM}there is no git repository at that address",
            id="404",
        ),
        pytest.param(
            "valhalla",
            _status(404),
            f"{_FROM}it answered HTTP 404",
            id="404_valhalla",
        ),
        pytest.param("valhalla", _status(200, b"<html>"), _NOT_A_SET, id="html"),
        pytest.param("valhalla", _status(200, b'"\xff"'), _NOT_A_SET, id="not_utf8"),
        pytest.param(
            "valhalla",
            _at("http://127.0.0.1:99999"),
            f"{_FROM}an unexpected OverflowError",
            id="anything_else",
        ),
    ],
)
def test_a_failed_read_names_the_kind_of_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    server: Callable[..., Any],
    says: str,
):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)

    logged: list[str] = []
    sink = logger.add(lambda line: logged.append(f"{line} {line.record['extra']}"), level="INFO")
    with server(tmp_path, monkeypatch) as url:
        with pytest.raises(UpstreamError) as failed:
            if reader == "valhalla":
                asyncio.run(
                    read_valhalla(
                        url,
                        ".yaml",
                        known=None,
                        bounds=ROOMY,
                        api_key="t0ken",
                        deadline=Deadline(60),
                    )
                )
            else:
                read_git(
                    url,
                    "main",
                    "",
                    (".yaml",),
                    work=tmp_path / "work",
                    known=None,
                    bounds=ROOMY,
                    token="t0ken",
                    deadline=Deadline(60),
                )
    logger.remove(sink)

    assert str(failed.value) == says
    secrets = ("hunter2", "pa55", "w0rd", "t0ken")
    assert not [line for line in logged for secret in secrets if secret in line]


# What a feed is made of besides its host, each value unlike the rest.
_PARTS = {
    "token": "t0k/q9+v4lue",
    "username": "us3r",
    "address": "addr3ss",
    "secret_path": "v4ult",
    "header": "h3ader",
    "target": "t4rget",
    "words": "w0rds",
    "file": "f1le",
}


def _spellings() -> set[str]:
    """Each part as it is, in pieces, percent-encoded with a newline, and as a login is sent."""
    logins = [f"{user}:{_PARTS['token']}" for user in (_PARTS["username"], "x-access-token")]
    encoded = {base64.b64encode(login.encode()).decode() for login in logins}
    ends = {quote(f"{part}{end}", safe="") for part in _PARTS.values() for end in ("", "\n")}
    pieces = {piece for part in _PARTS.values() for piece in re.findall(r"\w+", part)}
    return encoded | ends | pieces | set(_PARTS.values())


_SPELT = " ".join(sorted(_spellings()))


def _tunnel_to_no_tls(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.end_headers()
    handler.wfile.write(_SPELT.encode())
    handler.close_connection = True


def _nowhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    return contextlib.nullcontext("")


_HOST = "http://feed.invalid"
_FEED = "couldn't fetch from feed.invalid: "
_BOTH = ("git", "valhalla")
_ASKS = _status(401, _SPELT.encode(), www_authenticate=f'Basic realm="{_SPELT}"')
_MOVES = _status(302, location=f"http://other.invalid/{quote(_SPELT)}?key={quote(_SPELT)}")
_ANSWERED = "the git server answered with an error, or with something that isn't git"
_KINDS: list[tuple[str, tuple[str, ...], str, Callable[..., Any], str]] = [
    ("address", _BOTH, "https://127.0.0.1", _nowhere, "from 127.0.0.1: the host is blocked"),
    ("dns", _BOTH, _HOST, _nowhere, f"{_FEED}{_UNNAMED}"),
    (
        "tls",
        _BOTH,
        "https://feed.invalid",
        _served(_tunnel_to_no_tls),
        f"{_FEED}the TLS handshake failed",
    ),
    ("timeout", _BOTH, _HOST, _silent, f"{_FEED}it didn't answer in time"),
    ("redirect", _BOTH, _HOST, _MOVES, "it redirects to another address, which isn't followed"),
    ("401", ("git",), _HOST, _ASKS, f"{_FEED}it asks for credentials, or refuses these"),
    ("401", ("valhalla",), _HOST, _ASKS, f"{_FEED}it answered HTTP 401"),
    (
        "500",
        _BOTH,
        _HOST,
        _status(500, _SPELT.encode(), x_said=_SPELT),
        f"{_FEED}it answered HTTP 500",
    ),
    ("git_error", ("git",), _HOST, _git_says(_SPELT), f"{_FEED}{_ANSWERED}"),
    (
        "file",
        ("files",),
        "",
        _nowhere,
        "f1le.yaml couldn't be read: Permission denied",
    ),
    (
        "secret_backend",
        _BOTH,
        _HOST,
        _nowhere,
        "secret_path can't be read from the file backend: SecretNotFoundError, No such file",
    ),
]


@pytest.mark.parametrize(
    ("kind", "reader", "host", "server", "says"),
    [
        pytest.param(kind, reader, host, server, says, id=f"{kind}_{reader}")
        for kind, readers, host, server, says in _KINDS
        for reader in readers
    ],
)
def test_a_failed_fetch_gives_its_reason_in_fixed_words(
    lab,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    reader: str,
    host: str,
    server: Callable[..., Any],
    says: str,
):
    lab.settings.feeds.allowed_hosts = []
    lab.secrets = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    held = f"{SECRET_PREFIX}{_PARTS['secret_path']}"
    if kind != "secret_backend":
        lab.secrets.put(held, f"{_PARTS['token']}\n")
    if reader == "files":
        folder = lab.source / _PARTS["address"]
        folder.mkdir()
        (folder / f"{_PARTS['file']}.yaml").touch(mode=0)
        lab.feed(location=f"upstream/{_PARTS['address']}")
    else:
        lab.feed(
            **{"from": reader},
            location=f"{host}/{_PARTS['address']}",
            secret_path=held,
            username=_PARTS["username"] if reader == "git" else "",
        )

    logged: list[str] = []
    sink = logger.add(lambda line: logged.append(f"{line} {line.record['extra']}"), level="INFO")
    fetcher = FeedFetcher(lab.deps, retry_seconds=60)
    try:
        with server(tmp_path, monkeypatch) as url, caplog.at_level("INFO"):
            _through(monkeypatch, url)
            answer = fetcher.fetch("core")
    finally:
        logger.remove(sink)

    assert answer.state is FetchState.FAILED
    assert says in answer.detail
    stored = fetcher.last("core")
    assert stored is not None
    assert logged
    given = " ".join([str(answer), str(stored.result), *logged, caplog.text])
    if reader == "files":
        given = given.replace(f"{_PARTS['file']}.yaml", "")
    assert not [spelling for spelling in _spellings() if spelling in given]


@pytest.mark.parametrize(
    ("url", "host"),
    [
        pytest.param("https://Feed.example:8443/r.git", "feed.example", id="host"),
        pytest.param("https://[2001:db8::1]/r.git", "2001:db8::1", id="ipv6"),
        pytest.param("https://a.example/b@c.example/r.git", None, id="at_sign_in_path"),
        pytest.param("https://a.example/b%40c.example/r.git", None, id="encoded_at_sign"),
        pytest.param("https://a.example?b@c.example", None, id="at_sign_in_query"),
        pytest.param("https://a%2Fb/r.git", None, id="percent_sign"),
        pytest.param("https://[a/r.git", None, id="not_a_url"),
        pytest.param("", None, id="empty"),
    ],
)
def test_a_reason_names_only_a_plain_host(url: str, host: str | None):
    assert upstream.host_of(url) == (host or "the repository")


class _WritesOnce(Deadline):
    """Appends to a file at the first check after the listing, as a sync would."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path, self.checks = path, 0

    def check(self) -> None:
        self.checks += 1
        if self.checks == 2:
            with self.path.open("a", encoding="utf-8") as file:
                file.write("b: 2\n")


class _MovesUp(Deadline):
    """Moves a file to a directory already listed, before its own one is."""

    def __init__(self, root: Path, name: str) -> None:
        super().__init__()
        self.root, self.name, self.checks = root, name, 0

    def check(self) -> None:
        self.checks += 1
        if self.checks == 1:
            (self.root / "sub" / self.name).rename(self.root / self.name)


@pytest.mark.parametrize(
    ("moved", "outcome"),
    [
        pytest.param(
            "a.yaml", pytest.raises(UpstreamError, match="changed while it was read"), id="read"
        ),
        pytest.param("a.tmp", contextlib.nullcontext(), id="of_another_suffix"),
    ],
)
def test_a_file_moved_while_a_directory_is_listed_fails_the_read(tmp_path: Path, moved, outcome):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / moved).write_text("a: 1\n", encoding="utf-8")
    deadline = _MovesUp(tmp_path, moved)

    with outcome:
        read_directory(tmp_path, "", (".yaml",), known=None, bounds=ROOMY, deadline=deadline)


def test_a_file_whose_name_is_not_utf8_is_read_under_a_printable_one(tmp_path: Path):
    Path(os.fsdecode(os.path.join(os.fsencode(tmp_path), b"caf\xe9.yaml"))).write_text(
        "a: 1\n", encoding="utf-8"
    )

    found = read_directory(tmp_path, "", (".yaml",), known=None, bounds=ROOMY)

    assert found is not None
    assert [file.path for file in found.files] == ["caf\\xe9.yaml"]


@pytest.mark.parametrize(
    ("closed", "says"),
    [
        pytest.param(b"sub/closed", "rules/sub/closed couldn't be read", id="a_directory"),
        pytest.param(b"sub/c.yaml", "rules/sub/c.yaml couldn't be read", id="a_file"),
        pytest.param(b"sub/caf\xe9.yaml", "rules/sub/caf\\xe9.yaml couldn't", id="not_utf8"),
        pytest.param(b"", "rules couldn't be read", id="the_subdir_itself"),
        pytest.param(None, "rules/a.yaml changed while the directory was read", id="changed"),
    ],
)
def test_a_directory_read_that_fails_names_the_path_inside_the_feed(
    tmp_path: Path, closed: bytes | None, says: str
):
    root = tmp_path / "rules"
    (root / "sub").mkdir(parents=True)
    (root / "a.yaml").write_text("a: 1\n", encoding="utf-8")
    deadline = _WritesOnce(root / "a.yaml") if closed is None else Deadline()
    shut = None
    if closed is not None:
        shut = Path(os.fsdecode(os.path.join(os.fsencode(root), closed)))
        if closed.endswith(b".yaml"):
            shut.write_text("b: 2\n", encoding="utf-8")
        else:
            shut.mkdir(exist_ok=True)
        shut.chmod(0)
    try:
        with pytest.raises(UpstreamError) as failed:
            read_directory(
                tmp_path, "rules", (".yaml",), known=None, bounds=ROOMY, deadline=deadline
            )
    finally:
        if shut is not None:
            shut.chmod(0o755)

    assert str(failed.value).startswith(says), failed.value
    assert str(tmp_path) not in str(failed.value)
    if closed == b"":
        root.chmod(0)
        try:
            with pytest.raises(UpstreamError, match=r"^the directory couldn't be read"):
                read_directory(root, "", (".yaml",), known=None, bounds=ROOMY)
        finally:
            root.chmod(0o755)


def test_a_directory_is_read_without_following_links(origin):
    found = read_directory(origin, "rules", (".yaml",), known=None, bounds=ROOMY)

    assert found is not None
    assert [file.path for file in found.files] == ["rules/a.yaml"]
    assert sorted(found.skipped) == ["rules/big.yaml", "rules/binary.yaml"]
    assert read_directory(origin, "rules", (".yaml",), known=found.revision, bounds=ROOMY) is None
    with pytest.raises(UpstreamError):
        read_directory(origin, "..", (".yaml",), known=None, bounds=ROOMY)


def _client_hello(stream: BufferedIOBase) -> bytes:
    """A whole ClientHello, from however many TLS records and packets it comes in."""
    hello = b""
    while len(hello) < 4 or len(hello) < 4 + int.from_bytes(hello[1:4]):
        header = stream.read(5)
        if len(header) < 5:
            break
        hello += stream.read(int.from_bytes(header[3:5]))
    return hello


def _offered_suites(hello: bytes) -> set[int]:
    """The cipher suites a TLS ClientHello offers."""
    # The handshake header, version and random come before the session id.
    at = 4 + 2 + 32
    at += 1 + hello[at]
    size = int.from_bytes(hello[at : at + 2])
    return {int.from_bytes(hello[at + 2 + i : at + 4 + i]) for i in range(0, size, 2)}


@pytest.mark.parametrize("scheme", ["https", "http"], ids=["https", "http_sent_to_https"])
@pytest.mark.parametrize("source", ["git", "valhalla"])
@pytest.mark.parametrize(
    ("profile", "aes_128"),
    [pytest.param("public-web", True, id="public"), pytest.param("cnsa2", False, id="cnsa2")],
)
def test_a_fetch_handshakes_on_the_engine_s_tls_profile(
    lab, monkeypatch: pytest.MonkeyPatch, scheme: str, source: str, profile: str, aes_128: bool
):
    hellos: list[bytes] = []

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            self.send_response(200)
            self.end_headers()
            hellos.append(_client_hello(self.rfile))
            self.close_connection = True

        def _send_on(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", 0)))
            _reply(self, 302, location=self.path.replace("http:", "https:", 1))

        do_GET = do_POST = _send_on  # noqa: N815 - the names http.server calls

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name in ("all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{server.server_port}")
    # A proxy in the host's git config would take the place of this one.
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, os.devnull)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    lab.settings = DFESettings(
        env="dev", config_dir=lab.settings.config_dir, crypto_profile=profile
    )
    # A name that never resolves passes the reach check, and the proxy takes the connection.
    lab.feed(**{"from": source, "location": f"{scheme}://feeds.invalid/rules"})
    try:
        result = lab.fetch()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert result.state is FetchState.FAILED, result.detail
    assert hellos, result.detail
    assert (0x1301 in _offered_suites(hellos[0])) is aes_128


def _committed(source: Path, *items: dict[str, Any]) -> None:
    rules = source / "a.yaml"
    rules.write_text(item_file(*items), encoding="utf-8")
    porcelain.add(str(source), paths=[str(rules)])
    who = b"t <t@t>"
    porcelain.commit(str(source), message=b"rules", author=who, committer=who)


@pytest.mark.parametrize(
    ("p256", "taken"),
    [
        pytest.param(True, False, id="p256_chain_refused"),
        pytest.param(False, True, id="p384_chain_taken"),
    ],
)
def test_a_git_feed_is_read_over_https_on_the_engine_s_tls_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, p256: bool, taken: bool
):
    source, work = tmp_path / "source", tmp_path / "work"
    porcelain.init(str(source)).close()
    _committed(source, {"id": "one"})
    branch = porcelain.active_branch(str(source)).decode()
    (tmp_path / "pki").mkdir()

    def read(known: str | None = None, bounds: Bounds = ROOMY) -> Any:
        return read_git(url, branch, "", (".yaml",), work=work, known=known, bounds=bounds)

    with https_git_server(source, tmp_path / "pki", monkeypatch, p256=p256) as url:
        if not taken:
            with pytest.raises(UpstreamError, match="TLS handshake failed"):
                read()
            return
        with pytest.raises(UpstreamError, match="over 100 bytes"):
            read(bounds=Bounds(100, 100))
        first = read()
        unmoved = read(first.revision)
        _committed(source, {"id": "one"}, {"id": "two"})
        moved = read(first.revision)

    assert unmoved is None
    assert [file.path for file in moved.files] == ["a.yaml"]
    assert "two" in moved.files[0].text
    assert moved.revision != first.revision


@pytest.mark.parametrize("cron", ["", "every day", "99 * * * *", "0", "0s", "-5"])
def test_a_generated_hunt_s_schedule_is_one_the_runner_reads(cron: str):
    with pytest.raises(ValidationError, match="hunt_cron"):
        DFESettings(env="dev", feeds={"hunt_cron": cron})
