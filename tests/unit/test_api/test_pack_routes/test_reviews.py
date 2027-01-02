#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_reviews.py
#  Purpose:      A pack's answers carry the review that holds a change of it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""GET /packs and GET /packs/{name} say which review of a pack waits."""

import threading
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Self

import pytest
from dulwich.objects import Commit
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.api.v1 import packs as packs_module
from dfe_engine.gitcrud.routing import pr_branch_name
from dfe_engine.gitops.branch_history import TrackedHistory
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.source import models as source_models
from dfe_engine.yaml_utils import yaml_dump_string, yaml_load_string
from tests.support.deploy_remote import remote_blobs
from tests.support.held_callers import caller_in_group
from tests.unit.test_api.test_pack_routes.conftest import BAKERY, SETTINGS, TELCO, Bench, edit

pytestmark = [pytest.mark.unit, pytest.mark.requires_schemas]

RECORD = f"packs/{BAKERY}.yaml"
OTHER = f"packs/{TELCO}.yaml"
NOTE = "config/rules/note.yaml"
PR = "http://forge/pr/1"


def _reviews(bench: Bench) -> tuple[dict, dict | None]:
    """Each listed pack's review by name, and the bakery's as its single read gives it."""
    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))
    return {p["name"]: p["review"] for p in listed["items"]}, bench.get(BAKERY)["review"]


def _branch(pack: str, suffix: str = "1") -> str:
    """A review branch opened for a change of *pack*."""
    return pr_branch_name("packs", f"packs/{pack}", suffix)


def _delete(remote: Path, branch: str) -> None:
    with Repo(str(remote)) as repo:
        del repo.refs[Ref(f"refs/heads/{branch}".encode())]


def _held(bench: Bench, change: str, body: dict | None = None, pack: str = BAKERY) -> str:
    """Send a change that goes to review, and return its branch."""
    answer = bench.act(pack, change, body)
    assert answer.status_code == 202, answer.text
    return answer.json()["review_branch"]


def _record(remote: Path, branch: str = "") -> str | None:
    """The bakery's install record as *branch* of the remote holds it, else main."""
    blob = remote_blobs(remote, (RECORD,), branch).get(RECORD)
    if blob is None:
        return None
    with Repo(str(remote)) as repo:
        return repo[blob.encode()].as_raw_string().decode()


def _commit_record(bench: Bench, text: str | None) -> None:
    """Commit *text* as the bakery's record on main, or delete it for None."""
    files = {} if text is None else {RECORD: text}
    deletions = [RECORD] if text is None else []
    bench.crud.repo.publish(files, "on main", deletions=deletions)


def _squash(bench: Bench, branch: str) -> None:
    _commit_record(bench, _record(bench.remote, branch))


@pytest.mark.parametrize(
    "merge", [pytest.param(Bench.merge, id="merged"), pytest.param(_squash, id="squashed")]
)
@pytest.mark.parametrize(
    ("installed", "change", "body"),
    [
        pytest.param(
            False,
            "install",
            {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]},
            id="install",
        ),
        pytest.param(True, "update", {"parameters": {"min_celsius": 200}}, id="update"),
        pytest.param(True, "remove", None, id="remove"),
    ],
)
def test_a_held_change_shows_on_its_pack_until_it_is_merged(
    bench: Bench,
    merge: Callable[[Bench, str], None],
    installed: bool,
    change: str,
    body: dict | None,
) -> None:
    if installed:
        bench.install(BAKERY)
    before = _record(bench.remote)
    bench.hold()
    none = {BAKERY: None, TELCO: None}
    assert _reviews(bench) == (none, None)

    branch = _held(bench, change, body)

    review = {"branch": branch, "change": change, "url": None}
    assert _reviews(bench) == ({**none, BAKERY: review}, {**review, "url": PR})
    held = _record(bench.remote, branch) or before
    assert held is not None
    merge(bench, branch)
    assert _reviews(bench) == (none, None)
    # The merged branch stays, and main moving past it doesn't open the review again.
    _commit_record(bench, yaml_dump_string({**yaml_load_string(held), "version": "9.0.0"}))
    assert _reviews(bench) == (none, None)


class _Tomorrow(date):
    @classmethod
    def today(cls) -> Self:
        return cls.fromordinal(date.today().toordinal() + 1)


def test_a_held_source_change_sent_again_the_next_day_finds_its_review(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.install(BAKERY)
    schema = {"meta_schema": "meta/syslog", "meta_schema_version": "1.0.0", "ttl_days": 7}
    bench.ship(
        BAKERY, "1.1.0", lambda folder: edit(folder / "sources" / "oven-temps.yaml", schema=schema)
    )
    bench.hold()
    branch = _held(bench, "update")

    monkeypatch.setattr(source_models, "date", _Tomorrow)

    assert _held(bench, "update") == branch


def test_the_newest_of_a_packs_reviews_is_the_one_shown(bench: Bench) -> None:
    bench.install(BAKERY)
    bench.hold()
    _held(bench, "update", {"parameters": {"min_celsius": 200}})
    time.sleep(1)  # git stamps a commit in whole seconds

    branch = _held(bench, "remove")

    assert _reviews(bench)[0][BAKERY] == {"branch": branch, "change": "remove", "url": None}


def test_an_org_admin_sees_the_review_of_a_pack_of_its_org(bench: Bench, app, api_settings) -> None:
    bench.install(TELCO, orgs=["org_a", "org_b"])
    bench.hold()
    branch = _held(bench, "remove", pack=TELCO)
    ada = caller_in_group(
        app, api_settings, "ada", roles=["org_admin"], org_ids=[], scope="org:org_a"
    )
    held = dict(ada.headers)

    listed = bench.ok(bench.client.get("/api/v1/packs", headers=held))["items"]
    single = bench.ok(bench.client.get(f"/api/v1/packs/{TELCO}", headers=held))

    review = {"branch": branch, "change": "remove", "url": None}
    assert [(p["name"], p["review"]) for p in listed] == [(TELCO, review)]
    assert single["review"] == {**review, "url": PR}


def test_reviews_this_engine_holds_still_show_when_the_remote_is_gone(bench: Bench) -> None:
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    bench.remote.rename(bench.remote.with_name("gone.git"))

    assert _reviews(bench)[0][BAKERY]["branch"] == branch


@pytest.mark.parametrize(
    ("opened_for", "files", "shown"),
    [
        pytest.param(BAKERY, (NOTE,), {BAKERY: "update"}, id="its_record_unchanged"),
        pytest.param(BAKERY, (OTHER,), {BAKERY: "update"}, id="another_packs_record"),
        pytest.param(BAKERY, (RECORD, OTHER), {BAKERY: "update"}, id="both_records"),
        pytest.param("dairy", (RECORD,), {}, id="for_a_pack_that_isnt_there"),
    ],
)
def test_a_review_shows_on_the_pack_it_was_opened_for(
    bench: Bench, opened_for: str, files: tuple[str, ...], shown: dict[str, str]
) -> None:
    bench.install(BAKERY)
    bench.install(TELCO)
    bench.hold()
    texts = dict.fromkeys(files, "a: 1\n")

    bench.crud.repo.publish(texts, "held", branch=_branch(opened_for))

    def changes() -> dict[str, str]:
        listed = _reviews(bench)[0]
        return {name: review["change"] for name, review in listed.items() if review}

    assert changes() == shown
    bench.crud.repo.publish(texts, "squashed")
    assert changes() == {}


def test_a_review_shows_whatever_the_write_posture_is_now(bench: Bench) -> None:
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    bench.app.state.settings.gitops.mode = "solo"

    assert _reviews(bench)[0][BAKERY]["branch"] == branch


def test_a_review_just_held_here_is_read_with_no_fetch_while_a_write_runs(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    repo = bench.crud.repo
    monkeypatch.setattr(repo, "_fetch_refs", lambda **_: pytest.fail("a read fetched"))
    writing, read = threading.Event(), threading.Event()
    in_time: list[bool] = []

    def write() -> None:
        with repo._write_lock:
            writing.set()
            in_time.append(read.wait(20))

    writer = threading.Thread(target=write)
    writer.start()
    assert writing.wait(20)
    try:
        shown = _reviews(bench)[0][BAKERY]
    finally:
        read.set()
        writer.join()

    assert (shown["branch"], in_time) == (branch, [True])


def test_a_review_another_replica_holds_shows_after_the_next_fetch(
    bench: Bench, tmp_path: Path
) -> None:
    bench.hold()
    gitops = bench.app.state.settings.gitops
    other = GitopsRepo(
        local_path=str(tmp_path / "other"),
        repo_url=gitops.repo_url,
        branch=gitops.branch,
        push=True,
    )
    other.ensure()
    other.publish({RECORD: "a: 1\n"}, "held", branch=_branch(BAKERY))

    before = _reviews(bench)[0][BAKERY]
    other.publish({NOTE: "a: 1\n"}, "main moves")

    review = {"branch": _branch(BAKERY), "change": "install", "url": None}
    assert (before, _reviews(bench)[0][BAKERY]) == (None, review)


@pytest.mark.parametrize("url", ["/api/v1/packs", f"/api/v1/packs/{BAKERY}"], ids=["list", "one"])
def test_an_install_merged_during_a_read_is_in_review_or_installed(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    scan = packs_module.scan_records

    def then_merged(crud):
        stored = scan(crud)
        monkeypatch.setattr(packs_module, "scan_records", scan)
        bench.merge(branch)
        _delete(bench.remote, branch)
        return stored

    monkeypatch.setattr(packs_module, "scan_records", then_merged)

    def bakery() -> tuple[bool, bool]:
        answer = bench.ok(bench.client.get(url, headers=bench.headers))
        [pack] = [p for p in answer.get("items", [answer]) if p["name"] == BAKERY]
        return pack["installed_version"] is not None, pack["review"] is not None

    assert (bakery(), bakery()) == ((False, True), (True, False))


@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_a_damaged_git_object_leaves_packs_read_and_logs_once(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    bench.install(TELCO)
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    with Repo(str(bench.crud.repo_path)) as repo:
        head = repo[repo.refs[Ref(f"refs/heads/{branch}".encode())]]
        assert isinstance(head, Commit)
        tree = head.tree.decode()
    file = bench.crud.repo_path / ".git" / "objects" / tree[:2] / tree[2:]
    file.chmod(0o644)
    if damage == "missing":
        file.unlink()
    else:
        file.write_bytes(b"torn")
    logged: list[str] = []
    monkeypatch.setattr(
        packs_module.logger, "warning", lambda message, **_fields: logged.append(message)
    )

    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))["items"]

    shown = {p["name"]: (p["installed_version"] is not None, p["review"]) for p in listed}
    assert shown == {BAKERY: (False, None), TELCO: (True, None)}
    assert logged == ["Review branch left out: a git object of it is damaged"]


def test_a_review_that_cant_be_read_is_left_out_alone(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.hold()
    _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[TELCO]}, TELCO)
    blob = TrackedHistory.blob

    def torn(history: TrackedHistory, commit: bytes, path: str) -> bytes | None:
        if path == RECORD:
            raise KeyError("no such object")
        return blob(history, commit, path)

    monkeypatch.setattr(TrackedHistory, "blob", torn)
    shown = _reviews(bench)[0]

    assert shown[BAKERY] is None
    assert shown[TELCO]["change"] == "install"


def test_a_branch_whose_name_isnt_utf_8_is_passed_over(bench: Bench) -> None:
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    with Repo(str(bench.remote)) as repo:
        head = repo.refs[Ref(f"refs/heads/{branch}".encode())]
        repo.refs[Ref(f"refs/heads/dfe/packs/packs-{BAKERY}/".encode() + bytes([0xFF]))] = head

    assert _reviews(bench)[0][BAKERY]["branch"] == branch
