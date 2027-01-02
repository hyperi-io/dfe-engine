#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_rule_creates.py
#  Purpose:      A rule create never overwrites a rule, and a repeated write opens one review
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Two engine replicas over one deploy repo, each with its own clone, and one forge.

The app under test is one replica. The other is a rule registry over a second clone, which
writes in the gap between the app's check of a name and its commit or push.
"""

import contextlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from dulwich import porcelain
from dulwich.refs import Ref

from dfe_engine.api.deps import AuthContext, get_rule_registry
from dfe_engine.api.v1.rule_creates import _is_author
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.forge import ForgeError, PullRequest
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.deploy_repo import DeployRepoStore
from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import PendingRule, RuleRegistry
from tests.support.deploy_remote import seeded_remote
from tests.support.held_callers import define_role
from tests.support.present import present
from tests.unit.test_api.test_hunts_review_routing import _HUNT, _rebind, _search

pytestmark = pytest.mark.usefixtures("customer_orgs", "rule_sources")

_SOLO = {"environment": "dev", "mode": "solo"}
_TEAM = {"environment": "production", "mode": "team"}
_POSTURES = pytest.mark.parametrize("posture", [_SOLO, _TEAM], ids=["solo", "team"])
_API = pytest.mark.parametrize("api", ["/api/v1/rules", "/api/v1/rules-v2"], ids=["v1", "v2"])


class _Forge:
    """Refuses a second PR for a branch that has one open, as GitHub, GitLab and Forgejo do."""

    def __init__(self) -> None:
        self.open: list[str] = []
        self.before_next: Callable[[str], Any] | None = None

    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        before, self.before_next = self.before_next, None
        if before is not None:
            before(head)
        if head in self.open:
            raise ForgeError(f"A pull request already exists for acme:{head}.", status=422)
        self.open.append(head)
        return PullRequest(number=len(self.open), url=f"http://forge/{head}", branch=head)


def _rules_store(
    crud: GitCrud, posture: dict[str, str], forge: _Forge | None = None
) -> DeployRepoStore:
    return DeployRepoStore(
        crud, "rules", environment=posture["environment"], mode=posture["mode"], forge=forge
    )


@dataclass
class _Replicas:
    app: GitCrud
    other: GitCrud
    remote: str
    forge: _Forge
    # A commit's time is in whole seconds, so each write is made well after its account.
    clock_ahead: float = 5

    def at(self, posture: dict[str, str]) -> RuleRegistry:
        """Put both replicas at *posture*, and return the other's rule registry."""
        _rebind(
            self.app, environment=posture["environment"], mode=posture["mode"], forge=self.forge
        )
        return RuleRegistry(deploy_repo=_rules_store(self.other, posture, self.forge))

    def rules(self) -> dict[str, list[str]]:
        """Every condition the remote holds for each rule, on main and on its review branches."""
        held: dict[str, set[str]] = {}
        registry = RuleRegistry(deploy_repo=_rules_store(self.other, _SOLO))
        for name in registry.names():
            held.setdefault(name, set()).add(registry.get(name).where_clause)
        for change in self.other.repo.review_branch_files("config/rules"):
            where = change.content.partition("\nwhere_clause: ")[2].partition("\n")[0]
            held.setdefault(change.name.removesuffix(".yaml"), set()).add(where)
        return {name: sorted(wheres) for name, wheres in held.items()}


@pytest.fixture
def replicas(client, tmp_path, monkeypatch) -> _Replicas:
    remote, branch = seeded_remote(tmp_path)
    app, other = (
        GitCrud(
            GitopsRepo(
                local_path=str(tmp_path / name), repo_url=str(remote), branch=branch, push=True
            ),
            default_registry(),
        )
        for name in ("app", "other")
    )
    made = _Replicas(app, other, str(remote), _Forge())
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + made.clock_ahead)
    return made


def _rule(name: str, where: str) -> Rule:
    return Rule(
        rule_id=name,
        name="Slow Search",
        severity="medium",
        source_db="dfe",
        source_table="events",
        source="events",
        where_clause=where,
    )


def _body(api: str, name: str = "taken", where: str = "severity = 'high'") -> dict[str, Any]:
    source = {} if api.endswith("v2") else {"source": "events"}
    return {"name": name, "display_name": "Taken", "where_clause": where, **source}


@pytest.fixture(params=["before its fetch", "before its push"])
def once_checked(request, monkeypatch, replicas) -> Callable[[Callable[[], Any]], None]:
    """Run a write of the other replica's after the app found the name free."""
    target, method = (
        (DeployRepoStore, "put")
        if request.param == "before its fetch"
        else (GitopsRepo, "_push_refspec")
    )
    real = getattr(target, method)

    def race(write: Callable[[], Any]) -> None:
        raced: list[bool] = []

        def racing(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not raced:
                raced.append(True)
                write()
            return real(self, *args, **kwargs)

        monkeypatch.setattr(target, method, racing)

    return race


class TestTwoReplicasCreateAtOnce:
    @_API
    @_POSTURES
    def test_a_name_another_replica_took_first_is_refused(
        self, client, admin_headers, replicas, once_checked, posture, api
    ):
        other = replicas.at(posture)
        once_checked(lambda: other.save(_rule("taken", "a = 1"), create_only=True))

        answer = client.post(api, json=_body(api), headers=admin_headers)

        assert answer.status_code == 409, answer.text
        assert "'taken' already exists" in answer.text
        assert replicas.rules() == {"taken": ["a = 1"]}

    @_API
    @_POSTURES
    def test_a_create_from_search_takes_the_next_id(
        self, client, admin_headers, replicas, once_checked, posture, api
    ):
        other = replicas.at(posture)
        once_checked(lambda: other.save(_rule("slow-search", "a = 1"), create_only=True))

        answer = client.post(f"{api}/from-hyperdx", json=_search(), headers=admin_headers)

        assert answer.json()["id"] == "slow-search-2", answer.text
        assert replicas.rules() == {
            "slow-search": ["a = 1"],
            "slow-search-2": ["(severity = 'high')"],
        }

    @_POSTURES
    def test_a_search_the_other_replica_just_saved_is_not_saved_twice(
        self, client, admin_headers, replicas, once_checked, posture
    ):
        other = replicas.at(posture)
        same = _rule("slow-search", "(severity = 'high')")
        once_checked(lambda: other.save(same, create_only=True))

        answer = client.post("/api/v1/rules/from-hyperdx", json=_search(), headers=admin_headers)

        assert answer.json()["id"] == "slow-search"
        assert replicas.rules() == {"slow-search": ["(severity = 'high')"]}

    @_POSTURES
    def test_a_name_that_differs_only_in_case_is_taken(self, replicas, once_checked, posture):
        from dfe_engine.hunts.rule_registry import RuleExistsError

        other = replicas.at(posture)
        once_checked(lambda: other.save(_rule("taken", "a = 1"), create_only=True))

        with pytest.raises(RuleExistsError):
            get_rule_registry().save(_rule("Taken", "a = 2"), create_only=True)

        assert replicas.rules() == {"taken": ["a = 1"]}

    @_POSTURES
    def test_a_hunt_name_another_replica_took_first_is_refused(
        self, client, admin_headers, replicas, once_checked, posture
    ):
        replicas.at(_SOLO)
        get_rule_registry().save(_rule("taken", "a = 0"))
        replicas.at(posture)
        store = DeployRepoStore(replicas.other, "hunts", forge=replicas.forge, **posture)
        theirs = {**_HUNT, "rules": ["taken"], "description": "theirs"}
        once_checked(
            lambda: HuntConfigRegistry(deploy_repo=store).save("nightly", theirs, create_only=True)
        )

        mine = {**_HUNT, "name": "nightly", "rules": ["taken"], "description": "mine"}
        answer = client.post("/api/v1/hunts", json=mine, headers=admin_headers)

        assert answer.status_code == 409, answer.text
        assert "Hunt 'nightly' already exists" in answer.text
        waiting = replicas.other.repo.review_branch_files("config/hunts")
        kept = [change.content for change in waiting] or [store.text("nightly")]
        assert [("theirs" in text, "mine" in text) for text in kept] == [(True, False)]


class TestARepeatedSearchOnV2:
    @_POSTURES
    def test_the_first_rule_is_returned(self, client, admin_headers, replicas, posture):
        replicas.at(posture)
        url = "/api/v1/rules-v2/from-hyperdx"
        body = {**_search(), "description": "Slow ones"}

        answers = [client.post(url, json=body, headers=admin_headers).json() for _ in range(2)]
        changed = client.post(url, json={**body, "severity": "low"}, headers=admin_headers)

        assert [answer["id"] for answer in answers] == ["slow-search"] * 2
        assert "no new one was made" in answers[1]["warnings"][-1]
        assert changed.json()["id"] == "slow-search-2"

    @_API
    def test_a_rule_given_a_filter_since_is_another_rule(
        self, client, admin_headers, replicas, api
    ):
        replicas.at(_SOLO)
        url = f"{api}/from-hyperdx"
        first = client.post(url, json=_search(), headers=admin_headers).json()["id"]
        rules = get_rule_registry()
        rules.save(rules.get(first).model_copy(update={"cel_filter": "count > 1"}))

        again = client.post(url, json=_search(2), headers=admin_headers)

        assert again.json()["id"] == f"{first}-2"

    def test_a_rule_the_other_api_saved_with_a_source_is_another_rule(
        self, client, admin_headers, replicas
    ):
        replicas.at(_SOLO)

        made = [
            client.post(f"{api}/from-hyperdx", json=_search(), headers=admin_headers).json()["id"]
            for api in ("/api/v1/rules", "/api/v1/rules-v2")
        ]

        assert made == ["slow-search", "slow-search-2"]


class TestARepeatedWriteUnderReview:
    @staticmethod
    def _send(client, headers, api: str, verb: str, where: str = "severity = 'low'") -> Any:
        if verb == "create":
            return client.post(api, json=_body(api, "fresh", where), headers=headers)
        if verb == "update":
            body = {**_body(api, where=where)}
            del body["name"]
            return client.put(f"{api}/taken", json=body, headers=headers)
        return client.delete(f"{api}/taken", headers=headers)

    @pytest.fixture
    def held(self, client, admin_headers, replicas) -> _Replicas:
        replicas.at(_SOLO)
        get_rule_registry().save(_rule("taken", "(severity = 'high')"))
        replicas.at(_TEAM)
        return replicas

    @_API
    @pytest.mark.parametrize("verb", ["create", "update", "delete"])
    def test_the_same_change_opens_one_review(self, client, admin_headers, held, api, verb):
        answers = [self._send(client, admin_headers, api, verb) for _ in range(3)]

        assert len(held.forge.open) == 1
        assert {answer.status_code for answer in answers} == {answers[0].status_code}
        assert answers[0].is_success, answers[0].text
        assert [a.headers["X-DFE-Review-Required"] for a in answers] == ["true"] * 3

    @_API
    def test_another_change_opens_its_own(self, client, admin_headers, held, api):
        for where in ("severity = 'low'", "severity = 'medium'"):
            assert self._send(client, admin_headers, api, "update", where).status_code == 200
        assert self._send(client, admin_headers, api, "delete").status_code == 204

        assert len(held.forge.open) == 3

    @_API
    def test_another_callers_change_opens_its_own(self, client, admin_headers, held, api):
        get_rule_registry().delete("taken", created_by="someone-else")
        assert self._send(client, admin_headers, api, "delete").status_code == 204

        assert len(held.forge.open) == 2

    @_API
    def test_another_rule_under_a_waiting_name_is_refused(self, client, admin_headers, held, api):
        self._send(client, admin_headers, api, "create", "severity = 'low'")

        answer = self._send(client, admin_headers, api, "create", "severity = 'medium'")

        assert answer.status_code == 409
        assert f"'fresh' already exists on review branch {held.forge.open[0]}." in answer.text
        assert len(held.forge.open) == 1

    def test_a_later_account_with_the_authors_name_is_not_the_author(
        self, client, admin_headers, held
    ):
        now, held.clock_ahead = held.clock_ahead, -60
        self._send(client, admin_headers, "/api/v1/rules", "create")
        held.clock_ahead = now

        assert self._send(client, admin_headers, "/api/v1/rules", "create").status_code == 409

    def test_a_name_a_squashed_branch_still_holds_names_the_branch(
        self, client, admin_headers, held
    ):
        self._send(client, admin_headers, "/api/v1/rules", "create")
        [branch] = held.forge.open
        [change] = held.other.repo.review_branch_files("config/rules")
        held.other.repo.publish({f"config/rules/{change.name}": change.content}, "squash")
        RuleRegistry(deploy_repo=_rules_store(held.other, _SOLO)).delete("fresh")

        answer = self._send(client, admin_headers, "/api/v1/rules", "create", "a = 1")

        assert answer.status_code == 409
        assert f"on review branch {branch}." in answer.text
        assert "If that review was merged or closed, delete the branch" in answer.text

    @pytest.mark.parametrize("name", ["fresh-", "-fresh"])
    def test_a_repeat_of_a_name_with_a_dash_at_one_end_is_known(
        self, client, admin_headers, held, name
    ):
        body = _body("/api/v1/rules", name)

        answers = [client.post("/api/v1/rules", json=body, headers=admin_headers) for _ in range(2)]

        assert [answer.status_code for answer in answers] == [201, 201], answers[1].text
        assert len(held.forge.open) == 1

    @_API
    @pytest.mark.parametrize("why", ["the forge was down", "the PR was closed"])
    def test_a_repeated_search_opens_the_pr_it_lacks(self, client, admin_headers, held, api, why):
        def down(_branch: str) -> None:
            raise ForgeError("timed out")

        if why == "the forge was down":
            held.forge.before_next = down
        url = f"{api}/from-hyperdx"
        with contextlib.suppress(ForgeError):
            client.post(url, json=_search(), headers=admin_headers)
        held.forge.open.clear()

        again = client.post(url, json=_search(2), headers=admin_headers)

        assert again.json()["id"] == "slow-search", again.text
        [branch] = held.forge.open
        assert again.headers["X-DFE-PR-Url"] == f"http://forge/{branch}"
        assert "no new one was made" in again.json()["warnings"][-1]

    def test_another_callers_repeated_search_opens_no_pr(
        self, app, api_settings, client, admin_headers, held
    ):
        from tests.unit.test_api.test_hunts_review_routing import _caller_of

        url = "/api/v1/rules/from-hyperdx"
        first = client.post(url, json=_search(), headers=admin_headers).json()["id"]
        held.forge.open.clear()
        app.state.org_registry.create("ours", org_ids=["t-ours"])
        define_role(app, "org_author", ["rule:*"], scoped=True)

        again = _caller_of(app, api_settings, "someone", "ours").post(url, json=_search(2))

        assert again.json()["id"] == first
        assert held.forge.open == []

    @pytest.mark.parametrize("verb", ["create", "update", "delete"])
    def test_the_same_change_on_the_other_replica_opens_the_pr_first(
        self, client, admin_headers, held, verb
    ):
        """It arrives after this replica's push and before its PR."""
        held.forge.before_next = held.forge.open.append

        answer = self._send(client, admin_headers, "/api/v1/rules", verb)

        assert answer.is_success, answer.text
        assert answer.headers["X-DFE-Review-Required"] == "true"
        assert len(held.forge.open) == 1

    @pytest.mark.parametrize("verb", ["create", "update", "delete"])
    def test_a_repeat_opens_the_pr_again_when_it_was_closed(
        self, client, admin_headers, held, verb
    ):
        self._send(client, admin_headers, "/api/v1/rules", verb)
        [branch] = held.forge.open
        held.forge.open.clear()

        again = self._send(client, admin_headers, "/api/v1/rules", verb)

        assert held.forge.open == [branch]
        assert again.headers["X-DFE-PR-Url"] == f"http://forge/{branch}"

    @pytest.mark.parametrize("since", ["merged", "squashed", "changed"])
    def test_a_change_main_no_longer_lacks_or_starts_from_opens_its_own(
        self, client, admin_headers, held, since
    ):
        """The open branch would merge to nothing, or conflict."""
        before = get_rule_registry().get("taken")
        self._send(client, admin_headers, "/api/v1/rules", "update")
        [branch] = held.forge.open
        solo = RuleRegistry(deploy_repo=_rules_store(held.other, _SOLO))
        if since == "merged":
            _merge(held, branch)
        elif since == "squashed":
            [change] = held.other.repo.review_branch_files("config/rules")
            held.other.repo.publish({f"config/rules/{change.name}": change.content}, "squash")
        after = "(severity = 'high')" if since == "merged" else "a = 9"
        solo.save(before.model_copy(update={"where_clause": after}))

        assert self._send(client, admin_headers, "/api/v1/rules", "update").status_code == 200

        assert len(held.forge.open) == 2

    def test_a_deleted_rules_name_is_free_once_its_create_was_merged(
        self, client, admin_headers, held
    ):
        self._send(client, admin_headers, "/api/v1/rules", "create")
        _merge(held, held.forge.open.pop())
        RuleRegistry(deploy_repo=_rules_store(held.other, _SOLO)).delete("fresh")

        again = self._send(client, admin_headers, "/api/v1/rules", "create", "a = 1")

        assert again.status_code == 201, again.text
        assert len(held.forge.open) == 1

    @pytest.mark.parametrize("verb", ["create", "update", "delete"])
    def test_a_repeat_is_known_after_the_forge_merged_main_into_the_branch(
        self, client, admin_headers, held, verb
    ):
        self._send(client, admin_headers, "/api/v1/rules", verb)
        _update_branch(held, held.forge.open[0])

        assert self._send(client, admin_headers, "/api/v1/rules", verb).is_success

        assert len(held.forge.open) == 1

    def test_a_repeated_search_is_known_after_the_forge_merged_main_in(
        self, app, api_settings, client, held
    ):
        from tests.unit.test_api.test_hunts_review_routing import _caller_of

        define_role(app, "org_author", ["rule:*"], scoped=True)
        app.state.org_registry.create("ours", org_ids=["t-ours"])
        author = _caller_of(app, api_settings, "author", "ours")
        body = {**_search(), "hunt_name": "nightly"}
        first = author.post("/api/v1/rules/from-hyperdx", json=body).json()["id"]
        _update_branch(held, held.forge.open[0])

        assert author.post("/api/v1/rules/from-hyperdx", json=body).json()["id"] == first
        assert len(held.forge.open) == 1

    def test_a_repeated_hunt_write_opens_one_review(self, client, admin_headers, held):
        hunt = {"name": "nightly", **_HUNT, "rules": ["taken"]}

        for _ in range(2):
            answer = client.post("/api/v1/hunts", json=hunt, headers=admin_headers)
            assert answer.status_code == 201, answer.text

        assert len(held.forge.open) == 1


def test_a_long_name_a_waiting_hunt_gives_a_number_is_not_used_again(
    client, admin_headers, replicas
):
    """The number cuts the name short, so the hunt's file does not hold it whole."""
    label = "x" * 128
    replicas.at(_SOLO)
    for start, where in enumerate(("a = 1", "a = 2")):
        body = {**_search(start, where), "saved_search_name": label}
        client.post("/api/v1/rules/from-hyperdx", json=body, headers=admin_headers)
    second = "x" * 126 + "-2"
    replicas.at(_TEAM)
    hunt = {"name": "nightly", **_HUNT, "rules": [second]}
    assert client.post("/api/v1/hunts", json=hunt, headers=admin_headers).status_code == 201
    replicas.at(_SOLO)
    get_rule_registry().delete(second)
    replicas.at(_TEAM)

    body = {**_search(3, "a = 3"), "saved_search_name": label}
    made = client.post("/api/v1/rules/from-hyperdx", json=body, headers=admin_headers)

    assert made.json()["id"] == "x" * 126 + "-3"


def _take_branch(replicas: _Replicas, branch: str) -> tuple[str, bytes]:
    """Bring a review branch into the other replica's clone. Returns its path and main's name."""
    # dulwich refuses some pushes onto a branch merged in the second it was committed.
    replicas.clock_ahead += 1
    path = str(replicas.other.repo_path)
    refs = porcelain.fetch(path, replicas.remote).refs
    ref = Ref(f"refs/heads/{branch}".encode())
    porcelain.update_ref(path, ref, present(refs[ref]))
    return path, porcelain.active_branch(path)


def _merge(replicas: _Replicas, branch: str) -> None:
    """Merge a review on the remote with a merge commit, leaving its branch behind."""
    path, main = _take_branch(replicas, branch)
    porcelain.merge(path, branch, no_ff=True, author=b"forge <f@f>", committer=b"forge <f@f>")
    porcelain.push(path, replicas.remote, b"refs/heads/" + main)


def _update_branch(replicas: _Replicas, branch: str) -> None:
    """Merge main into a review branch, as a forge's "update branch" button does."""
    replicas.other.repo.publish({"other.txt": "x\n"}, "main moves on")
    path, main = _take_branch(replicas, branch)
    porcelain.checkout(path, branch)
    porcelain.merge(path, main, author=b"forge <f@f>", committer=b"forge <f@f>")
    porcelain.push(path, replicas.remote, f"refs/heads/{branch}".encode())
    porcelain.checkout(path, main)


@pytest.mark.parametrize(
    ("made", "author"),
    [(99.5, True), (100.85, True), (101.0, False), (math.inf, False)],
    ids=["earlier", "in the commit's second", "the next second", "unknown"],
)
def test_the_author_of_a_waiting_rule_was_made_before_its_commit(made, author):
    pending = PendingRule(name="a", branch="b", actor="amy", committed_at=100)
    user = AuthContext(user_id="amy", roles=[])

    assert _is_author(pending, user, made) is author
