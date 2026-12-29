#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_feed_fetch.py
#  Purpose:      A fetch commits one change to a feed's catalogue, or nothing
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Fetches of a files feed over a real deploy repo, and the git reader over a real repository."""

import asyncio
import contextlib
import gzip
import json
import os
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
import yaml
from dulwich import porcelain
from dulwich.repo import Repo
from dulwich.server import DictBackend
from dulwich.web import make_wsgi_chain
from pydantic import ValidationError
from scalo.api import ProblemError

from dfe_engine.feeds.fetch import FetchDeps, FetchState, fetch_feed, review_waiting
from dfe_engine.feeds.lease import Held, LeaseLostError
from dfe_engine.feeds.models import Feed
from dfe_engine.feeds.reach import check_reach
from dfe_engine.feeds.schedule import FeedFetcher
from dfe_engine.feeds.upstream import (
    MAX_FILE_BYTES,
    Bounds,
    Deadline,
    UpstreamError,
    read_directory,
    read_git,
    read_valhalla,
)
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.forge import ForgejoForge
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.settings import DFESettings
from tests.support.deploy_remote import remote_files, seeded_remote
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
            secrets=None,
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

    def upstream(self, path: str, *items: dict[str, Any]) -> None:
        (self.source / path).write_text(item_file(*items), encoding="utf-8")

    def fetch(self, **kwargs: Any):
        return fetch_feed(self.deps(), "core", actor="tester", **kwargs)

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
                {"rule_id": at, "origin": {"feed": "core", "item": f"i{at}", "source": "wef"}},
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


def test_a_broken_item_that_runs_counts_as_stopped_when_it_is_removed(lab):
    lab.settings.feeds.large_removal_rules = 0
    lab.upstream("a.yaml", {"id": "i0"}, {"id": "i1"})
    lab.fetch()
    lab.running(2)
    _break(lab, "core/i1")
    lab.upstream("a.yaml", {"id": "i0"})

    held = lab.fetch()

    assert (held.state, held.stops) == (FetchState.HELD, ("wef_1",)), held.detail


def test_a_feed_switched_off_during_a_fetch_commits_nothing(lab):
    lab.upstream("a.yaml", {"id": "one"})

    class SwitchingOff(MadeUpType):
        def parse(self, path: str, text: str):
            lab.feed(enabled=False)
            return super().parse(path, text)

    lab.types = {NAME: SwitchingOff()}

    assert lab.fetch().state is FetchState.OFF
    assert lab.items() == []


@pytest.mark.parametrize("opened", [False, True], ids=["none_open", "one_open"])
def test_a_waiting_branch_with_no_pull_request_gets_one(lab, opened: bool):
    pulls: list[dict[str, Any]] = []
    down = [True]

    def forge(handler: BaseHTTPRequestHandler) -> None:
        if handler.command == "GET":
            page = pulls if "page=1" in handler.path else []
            _reply(handler, 200, json.dumps(page).encode())
        elif down[0]:
            _reply(handler, 500, b'{"message": "down"}')
        else:
            sides = {"ref": branch, "repo_id": 1}
            url = "http://forge.example/pulls/1"
            pulls.append({"number": 1, "html_url": url, "head": sides, "base": sides})
            pulls[-1]["base"] = {"ref": "main", "repo_id": 1}
            _reply(handler, 201, json.dumps(pulls[-1]).encode())

    lab.upstream("a.yaml", {"id": "one"})
    with _serving(forge) as url:
        lab.posture = WritePosture(
            environment="production",
            mode="team",
            forge=ForgejoForge(api_base=url, owner="acme", repo="deploy"),
        )
        first = lab.fetch()
        branch = lab.fetch(dry_run=True).branch
        down[0] = False
        if opened:
            sides = {"ref": branch, "repo_id": 1}
            pulls.append({"number": 7, "html_url": "http://forge.example/pulls/7", "head": sides})
            pulls[-1]["base"] = {"ref": lab.crud.repo.branch, "repo_id": 1}
        again = lab.fetch()

    assert first.state is FetchState.FAILED, first.detail
    assert (again.state, again.branch) == (FetchState.WAITING, branch)
    assert again.pr_url == f"http://forge.example/pulls/{7 if opened else 1}"
    assert len(pulls) == 1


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

    assert review_waiting(lab.crud, "core") is None
    assert lab.fetch().state is FetchState.REVIEW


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
    ],
)
def test_a_feed_that_cannot_be_scheduled_or_holds_a_credential_is_refused(fields, says):
    doc = {"type": NAME, "from": "git", "location": "https://host.example/r.git"} | fields

    if not says:
        Feed.model_validate(doc)
        return
    with pytest.raises(ValidationError, match=says) as refused:
        Feed.model_validate(doc)
    assert "hunter2" not in str(refused.value)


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


def test_a_fetcher_turns_an_unexpected_failure_into_a_failed_fetch():
    def broken() -> FetchDeps:
        raise ConnectionError("password=hunter2")

    result = FeedFetcher(broken, retry_seconds=60).fetch("core")

    assert (result.state, result.detail) == (FetchState.FAILED, "the fetch failed: ConnectionError")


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
    with pytest.raises(ProblemError):
        check_reach(feed, settings)


@contextmanager
def _serving(answer: Callable[[BaseHTTPRequestHandler], None]) -> Generator[str]:
    """A local HTTP server that answers every request with *answer*."""

    class Answer(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", 0)))
            with contextlib.suppress(ConnectionError):
                answer(self)

        do_GET = do_POST = _answer  # noqa: N815 - the names http.server calls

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


def _silent(handler: BaseHTTPRequestHandler) -> None:
    time.sleep(4)


def _trickle(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("content-type", "application/x-git-upload-pack-advertisement")
    handler.send_header("content-length", "1000")
    handler.end_headers()
    for _ in range(20):
        handler.wfile.write(b"f")
        handler.wfile.flush()
        time.sleep(0.2)


@pytest.mark.parametrize("answer", [_silent, _trickle])
@pytest.mark.parametrize("reader", ["git", "valhalla"])
async def test_a_stalled_server_ends_the_fetch_at_its_deadline(tmp_path: Path, answer, reader: str):
    with _serving(answer) as url:
        began = time.monotonic()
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

    assert time.monotonic() - began < 3.5


def test_a_stalled_feed_fails_and_the_next_one_is_fetched(lab):
    lab.settings.feeds.fetch_seconds = 1
    lab.settings.feeds.allowed_hosts = []
    lab.upstream("a.yaml", {"id": "one"})
    with _serving(_silent) as url:
        lab.put("feeds", "aaa", {"type": NAME, "from": "git", "location": f"{url}/r.git"})
        fetcher = FeedFetcher(lab.deps, retry_seconds=60)
        stalled = fetch_feed(lab.deps(), "aaa", actor="tester")
    after = fetcher.fetch("core")

    assert stalled.state is FetchState.FAILED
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
    ("location", "taken"),
    [
        pytest.param("/moved{path}", True, id="same_host"),
        pytest.param("http://127.0.0.2:9/moved{path}", False, id="another_host"),
        pytest.param("file:///etc/passwd", False, id="another_scheme"),
    ],
)
async def test_valhalla_follows_a_redirect_to_the_same_host_only(location: str, taken: bool):
    with _redirecting(location, lambda handler: _reply(handler, 200, _RULES)) as url:
        if not taken:
            with pytest.raises(UpstreamError, match=r"redirects to .*(127\.0\.0\.2|file)"):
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
    ],
)
def test_git_follows_a_redirect_to_the_same_host_only(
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
            with pytest.raises(UpstreamError, match=r"redirects to http://127\.0\.0\.2:9"):
                read()
            return
        found = read()
    finally:
        server.shutdown()
        server.server_close()

    assert [file.path for file in found.files] == ["rules/a.yaml"]


_RULES = json.dumps({"rules": [{"id": "one"}, {"id": "two"}]}).encode()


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


async def test_a_valhalla_rule_keeps_its_strings_and_the_one_file_limit():
    text = {"id": "one", "title": "on", "description": "1:23", "author": "a\u2028b\x7fc"}
    big = {"id": "big", "title": "x" * MAX_FILE_BYTES}
    body = json.dumps({"rules": [text, big]}).encode()
    with _valhalla(body) as url:
        found = await read_valhalla(url, ".yaml", known=None, bounds=ROOMY)

    assert found is not None
    assert [yaml.safe_load(file.text) for file in found.files] == [text]
    assert list(found.skipped) == ["big.yaml"]


def test_a_directory_that_cannot_be_listed_is_not_read(tmp_path):
    (tmp_path / "a.yaml").write_text("a: 1\n", encoding="utf-8")
    closed = tmp_path / "closed"
    closed.mkdir()
    (closed / "b.yaml").write_text("b: 2\n", encoding="utf-8")
    closed.chmod(0)
    try:
        with pytest.raises(UpstreamError, match="closed couldn't be read"):
            read_directory(tmp_path, "", (".yaml",), known=None, bounds=ROOMY)
    finally:
        closed.chmod(0o755)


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


def test_a_file_that_changes_under_the_read_fails_the_fetch(tmp_path):
    path = tmp_path / "a.yaml"
    path.write_text("a: 1\n", encoding="utf-8")

    with pytest.raises(UpstreamError, match="changed while"):
        read_directory(
            tmp_path, "", (".yaml",), known=None, bounds=ROOMY, deadline=_WritesOnce(path)
        )


def test_a_directory_is_read_without_following_links(origin):
    found = read_directory(origin, "rules", (".yaml",), known=None, bounds=ROOMY)

    assert found is not None
    assert [file.path for file in found.files] == ["rules/a.yaml"]
    assert sorted(found.skipped) == ["rules/big.yaml", "rules/binary.yaml"]
    assert read_directory(origin, "rules", (".yaml",), known=found.revision, bounds=ROOMY) is None
    with pytest.raises(UpstreamError):
        read_directory(origin, "..", (".yaml",), known=None, bounds=ROOMY)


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
            with pytest.raises(UpstreamError, match="SSL"):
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


@pytest.mark.parametrize("cron", ["", "every day", "99 * * * *"])
def test_a_generated_hunt_s_schedule_is_one_the_runner_reads(cron: str):
    with pytest.raises(ValidationError, match="hunt_cron"):
        DFESettings(env="dev", feeds={"hunt_cron": cron})
