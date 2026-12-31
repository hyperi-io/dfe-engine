#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_reviews.py
#  Purpose:      A pack's answers carry the review that holds a change of it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where writes are held, GET /packs and GET /packs/{name} say which review waits."""

import time
from collections.abc import Callable
from pathlib import Path

import pytest
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.yaml_utils import yaml_dump_string, yaml_load_string
from tests.support.deploy_remote import remote_blobs
from tests.support.held_callers import caller_in_group
from tests.unit.test_api.test_pack_routes.conftest import BAKERY, SETTINGS, TELCO, Bench

pytestmark = [pytest.mark.unit, pytest.mark.requires_schemas]

RECORD = f"packs/{BAKERY}.yaml"
PR = "http://forge/pr/1"


def _reviews(bench: Bench) -> tuple[dict, dict | None]:
    """Each listed pack's review by name, and the bakery's as its single read gives it."""
    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))
    return {p["name"]: p["review"] for p in listed["items"]}, bench.get(BAKERY)["review"]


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


def test_a_pack_is_still_read_when_the_review_branches_cant_be(bench: Bench) -> None:
    bench.hold()
    _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    bench.remote.rename(bench.remote.with_name("gone.git"))

    assert _reviews(bench) == ({BAKERY: None, TELCO: None}, None)


def test_a_branch_whose_name_isnt_utf_8_is_passed_over(bench: Bench) -> None:
    bench.hold()
    branch = _held(bench, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    with Repo(str(bench.remote)) as repo:
        head = repo.refs[Ref(f"refs/heads/{branch}".encode())]
        repo.refs[Ref(f"refs/heads/dfe/packs/packs-{BAKERY}/".encode() + bytes([0xFF]))] = head

    assert _reviews(bench)[0][BAKERY]["branch"] == branch
