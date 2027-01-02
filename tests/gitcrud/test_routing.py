#  Project:      dfe-engine
#  File:         tests/gitcrud/test_routing.py
#  Purpose:      Direct-vs-PR write routing over a real repo + bare remote
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""route_write: dev/solo commit to main. Production+team goes to a review PR.

The exception is a write following a merged review, which production+team commits to main.

Real dulwich repos throughout: a bare remote stands in for the deploy repo, so the
side-branch push is a real git operation. The forge (an EXTERNAL service) is a
small recording double at the ForgeProvider interface. Its real REST behaviour is
covered in test_forge.py.
"""

import pytest
from dulwich import porcelain
from dulwich.objects import Commit, ObjectID
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.gitcrud import GitCrud, ResourceNotFoundError, default_registry
from dfe_engine.gitcrud.commit_policy import (
    CommitContext,
    ResourceNameError,
    build_message,
    message_actor,
)
from dfe_engine.gitcrud.forge import ForgeError, PullRequest
from dfe_engine.gitcrud.routing import (
    MergedReview,
    ReviewRequiredError,
    WriteOutcome,
    WritePosture,
    create_branch_name,
    pr_branch_name,
    route_write,
)
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.governance import ActionDef, ActionStore, VarChange
from tests.support.present import present


class _RecordingForge:
    """A ForgeProvider double that records the PR it was asked to open."""

    def __init__(self, url: str = "http://forge/pr/1") -> None:
        self.calls: list[dict] = []
        self._url = url

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.calls.append({"head": head, "base": base, "title": title, "body": body})
        return PullRequest(number=1, url=self._url, branch=head)


def _seed_bare(tmp_path):
    """A bare remote seeded with a ``main`` branch (mirrors a real deploy repo)."""
    bare = tmp_path / "remote.git"
    porcelain.init(str(bare), bare=True)
    seed = tmp_path / "seed"
    porcelain.init(str(seed))
    (seed / "README.md").write_text("seed\n")
    porcelain.add(str(seed), paths=[str(seed / "README.md")])
    porcelain.commit(str(seed), message=b"seed", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), str(bare), f"refs/heads/{branch}:refs/heads/main".encode())
    return bare


def _remote_main(bare) -> str:
    with Repo(str(bare)) as r:
        return r.refs[Ref(b"refs/heads/main")].decode()


def _remote_refs(bare) -> list[str]:
    with Repo(str(bare)) as r:
        return sorted(k.decode() for k in r.refs.allkeys())


@pytest.fixture
def wired(tmp_path):
    """GitCrud over a real clone of a seeded bare remote (push enabled)."""
    bare = _seed_bare(tmp_path)
    repo = GitopsRepo(
        local_path=str(tmp_path / "work"), repo_url=str(bare), push=True, branch="main"
    )
    repo.ensure()
    return GitCrud(repo, default_registry()), bare


def _set_helm(gc: GitCrud, value: int):
    return lambda branch: gc.set_key(
        "helmvars", "receiver-default", "keda.maxReplicas", value, "alice", branch=branch
    )


def test_dev_posture_commits_direct_to_main(wired):
    gc, bare = wired
    before = _remote_main(bare)
    outcome = route_write(
        gc=gc,
        forge=None,  # dev never needs a forge
        environment="dev",
        mode="team",
        rbac_class="helmvars",
        resource="helmvars/receiver-default:keda.maxReplicas",
        actor="alice",
        title="cfg(receiver-default): set",
        body="why",
        write=_set_helm(gc, 10),
    )
    assert outcome.changed is True
    assert outcome.review_required is False
    assert outcome.branch is None
    # applied on main, and the remote main moved
    assert gc.get("helmvars", "receiver-default")["keda"]["maxReplicas"] == 10
    assert _remote_main(bare) != before


def test_prod_team_routes_to_review_pr(wired):
    gc, bare = wired
    main_before = _remote_main(bare)
    forge = _RecordingForge(url="http://forge/pr/42")

    outcome = route_write(
        gc=gc,
        forge=forge,
        environment="production",
        mode="team",
        rbac_class="helmvars",
        resource="helmvars/receiver-default:keda.maxReplicas",
        actor="alice",
        title="cfg(receiver-default): set keda.maxReplicas",
        body="please review",
        write=_set_helm(gc, 10),
    )

    # the change was routed to a PR, not committed to main
    assert outcome.review_required is True
    assert outcome.pr_url == "http://forge/pr/42"
    assert present(outcome.branch).startswith("dfe/helmvars/")
    assert outcome.changed is True

    # the forge was asked to open exactly one PR from the branch onto main
    assert len(forge.calls) == 1
    assert forge.calls[0]["base"] == "main"
    assert forge.calls[0]["head"] == outcome.branch

    # main is untouched: locally the value never landed, remote main did not move
    with pytest.raises(ResourceNotFoundError):
        gc.get("helmvars", "receiver-default")
    assert _remote_main(bare) == main_before
    # the review branch really was pushed to the remote
    assert f"refs/heads/{outcome.branch}" in _remote_refs(bare)


@pytest.mark.parametrize(
    ("mode", "marked"), [("solo", True), ("team", False)], ids=["main", "review branch"]
)
def test_only_a_commit_made_to_main_skips_the_checks(wired, mode, marked):
    gc, bare = wired
    message = build_message(CommitContext("cfg", "receiver-default", "set", actor="alice"))

    def write(branch):
        return gc.put("helmvars", "receiver-default", {"a": 1}, "alice", message, branch=branch)

    outcome = _held_write(gc, _RecordingForge(), write, mode=mode)

    with Repo(str(bare)) as remote:
        head = remote.refs[Ref(f"refs/heads/{outcome.branch or 'main'}".encode())]
        commit = remote[head]
    assert isinstance(commit, Commit)
    written = commit.message.decode()
    assert ("[skip ci]" in written) is marked
    assert message_actor(written) == "alice"


def test_prod_team_refused_without_forge(wired):
    gc, bare = wired
    main_before = _remote_main(bare)
    with pytest.raises(ReviewRequiredError):
        route_write(
            gc=gc,
            forge=None,
            environment="production",
            mode="team",
            rbac_class="helmvars",
            resource="helmvars/receiver-default:keda.maxReplicas",
            actor="alice",
            title="cfg(receiver-default): set",
            body="why",
            write=_set_helm(gc, 10),
        )
    # nothing written anywhere
    with pytest.raises(ResourceNotFoundError):
        gc.get("helmvars", "receiver-default")
    assert _remote_main(bare) == main_before
    assert _remote_refs(bare) == ["HEAD", "refs/heads/main"]


def test_a_held_write_with_no_forge_that_changes_nothing_names_no_branch(wired):
    gc, bare = wired
    _set_helm(gc, 10)("")

    outcome = WritePosture(environment="production", mode="team").route(
        gc=gc,
        cls_name="helmvars",
        name="receiver-default",
        actor="alice",
        title="cfg(receiver-default): set",
        write=_set_helm(gc, 10),
    )

    assert outcome == WriteOutcome(changed=False)
    assert _remote_refs(bare) == ["HEAD", "refs/heads/main"]


def test_prod_team_solo_posture_commits_direct(wired):
    gc, bare = wired
    # solo posture: the gate permits direct commit even in production
    outcome = route_write(
        gc=gc,
        forge=None,
        environment="production",
        mode="solo",
        rbac_class="helmvars",
        resource="helmvars/receiver-default:keda.maxReplicas",
        actor="alice",
        title="cfg(receiver-default): set",
        body="why",
        write=_set_helm(gc, 5),
    )
    assert outcome.changed is True
    assert outcome.review_required is False
    assert gc.get("helmvars", "receiver-default")["keda"]["maxReplicas"] == 5


def test_prod_team_noop_write_opens_no_pr(wired):
    gc, bare = wired
    # seed the value on main directly, then a routed write of the SAME value is a
    # no-op: nothing to review, so no branch is pushed and no PR is opened.
    gc.set_key("helmvars", "receiver-default", "keda.maxReplicas", 10, "seed")
    refs_before = _remote_refs(bare)
    forge = _RecordingForge()
    outcome = route_write(
        gc=gc,
        forge=forge,
        environment="production",
        mode="team",
        rbac_class="helmvars",
        resource="helmvars/receiver-default:keda.maxReplicas",
        actor="alice",
        title="cfg(receiver-default): set",
        body="why",
        write=_set_helm(gc, 10),
    )
    assert outcome.changed is False
    assert outcome.review_required is False
    assert forge.calls == []
    assert _remote_refs(bare) == refs_before


# (environment, mode, forge, protected, rbac_class, reviewed) for a write that follows a merged review.
_FOLLOWS_REVIEW = {
    "production+team": ("production", "team", True, False, "helmvars", False),
    "production+team, no forge": ("production", "team", False, False, "helmvars", False),
    "protected var": ("production", "team", True, True, "helmvars", True),
    "governance class": ("production", "team", True, False, "governance", True),
    "solo": ("production", "solo", True, False, "helmvars", False),
    "dev": ("dev", "team", True, False, "helmvars", False),
}


@pytest.mark.parametrize("case", _FOLLOWS_REVIEW)
def test_a_write_following_a_merged_review_lifts_only_the_production_posture_pr(wired, case):
    environment, mode, with_forge, protected, rbac_class, reviewed = _FOLLOWS_REVIEW[case]
    gc, bare = wired
    main_before = _remote_main(bare)
    forge = _RecordingForge()

    outcome = route_write(
        gc=gc,
        forge=forge if with_forge else None,
        environment=environment,
        mode=mode,
        rbac_class=rbac_class,
        resource="helmvars/receiver-default",
        actor="engine",
        title="cfg(receiver-default): sync routing",
        body="why",
        write=_set_helm(gc, 10),
        protected=protected,
        follows_review=True,
    )

    assert outcome.changed is True
    assert outcome.review_required is reviewed
    assert outcome.auto_merged is False
    assert len(forge.calls) == int(reviewed)
    assert (_remote_main(bare) == main_before) is reviewed
    if not reviewed:
        assert gc.get("helmvars", "receiver-default")["keda"]["maxReplicas"] == 10
        assert _remote_refs(bare) == ["HEAD", "refs/heads/main"]


@pytest.mark.parametrize(
    ("resource", "version"),
    [
        ("sources/fw-logs", "1.0.0\nDFE-Actor: someone-else"),
        ("sources/fw-logs\nDFE-Role: admin", "1.0.0"),
        ("sources/../governance", "1.0.0"),
        ("", "1.0.0"),
        ("sources/fw-logs", ""),
    ],
)
def test_a_merged_review_refuses_a_name_that_could_forge_a_trailer(resource, version):
    with pytest.raises(ResourceNameError):
        MergedReview(resource, version)


def test_a_merged_review_names_itself_in_one_trailer():
    review = MergedReview("sources/fw-logs", "2.0.0")

    assert review.trailer == {"DFE-Follows-Review": "sources/fw-logs@2.0.0"}


class _OnePerBranchForge(_RecordingForge):
    """Answers a second PR for a branch as GitHub does, or with *status*."""

    def __init__(self, status: int = 422) -> None:
        super().__init__()
        self._status = status

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        if head in [call["head"] for call in self.calls]:
            raise ForgeError(f"A pull request already exists for acme:{head}.", status=self._status)
        return super().open_pull_request(head=head, base=base, title=title, body=body)


def _invoke_action(gc: GitCrud):
    store = ActionStore(gc)
    change = VarChange(cls="helmvars", name="receiver-default", path="replicas", value=3)
    store.save(
        ActionDef(name="scale", description="x", required_action="a:b", changes=[change]), "admin"
    )
    return lambda branch: store.invoke("scale", "alice", branch=branch)


def _held_write(gc: GitCrud, forge: _RecordingForge, write, mode: str = "team"):
    return route_write(
        gc=gc,
        forge=forge,
        environment="production",
        mode=mode,
        rbac_class="helmvars",
        resource="helmvars/receiver-default",
        actor="alice",
        title="t",
        body="b",
        write=write,
    )


@pytest.mark.parametrize("made", [lambda gc: _set_helm(gc, 10), _invoke_action])
def test_a_held_write_sent_again_answers_with_its_open_review(wired, made):
    gc, bare = wired
    write, forge = made(gc), _OnePerBranchForge()

    first, again = (_held_write(gc, forge, write) for _ in range(2))

    assert again.branch == first.branch
    assert (again.review_required, again.pr_url) == (True, None)
    assert [ref for ref in _remote_refs(bare) if "/dfe/" in ref] == [f"refs/heads/{first.branch}"]


def test_a_pr_another_replica_opened_first_is_the_review(wired):
    gc, _ = wired
    forge = _OnePerBranchForge()
    write = _set_helm(gc, 10)

    def raced(branch):
        made = write(branch)
        forge.open_pull_request(head=branch, base="main", title="t", body="b")
        return made

    outcome = _held_write(gc, forge, raced)

    assert (outcome.review_required, outcome.pr_url) == (True, None)
    assert outcome.branch == forge.calls[0]["head"]


@pytest.mark.parametrize("sent", [1, 2])
def test_a_forge_that_refuses_a_pr_for_another_reason_is_an_error(wired, sent):
    gc, _ = wired

    class _NoCommits(_RecordingForge):
        def open_pull_request(self, *, head, base, title, body) -> PullRequest:
            if len(self.calls) == sent - 1:
                raise ForgeError(f"No commits between {base} and {head}", status=422)
            return super().open_pull_request(head=head, base=base, title=title, body=body)

    forge = _NoCommits()
    for _ in range(sent - 1):
        _held_write(gc, forge, _set_helm(gc, 10))

    with pytest.raises(ForgeError):
        _held_write(gc, forge, _set_helm(gc, 10))


def test_a_forge_that_fails_on_a_held_write_sent_again_is_still_an_error(wired):
    gc, _ = wired
    forge = _OnePerBranchForge(status=500)
    _held_write(gc, forge, _set_helm(gc, 10))

    with pytest.raises(ForgeError):
        _held_write(gc, forge, _set_helm(gc, 10))


@pytest.mark.parametrize("branch", ["", "dfe/rule/rules-x/new"], ids=["main", "review"])
def test_a_create_only_write_in_a_batch_is_refused(wired, branch):
    gc, _ = wired

    with pytest.raises(ValueError, match="never in a batch"), gc.batch("several"):
        gc.put("rules", "x", {"where_clause": "a = 1"}, "alice", branch=branch, create_only=True)


@pytest.mark.parametrize("name", ["auth.lock", "a..b", "x...lock"])
def test_a_branch_of_a_name_git_would_refuse_can_be_stored(tmp_path, name):
    branch = pr_branch_name("rules", f"rules/{name}", "id")

    assert ".." not in branch
    assert not [part for part in branch.split("/") if part.endswith(".lock")]
    with Repo.init(str(tmp_path)) as repo:
        repo.refs[Ref(f"refs/heads/{branch}".encode())] = ObjectID(b"0" * 40)


@pytest.mark.parametrize("name_of", [create_branch_name, lambda c, r: pr_branch_name(c, r, "id")])
def test_a_long_name_has_a_branch_of_its_own_that_git_can_store(tmp_path, name_of):
    names = [name_of("rules", "core/" + "a" * 250 + last) for last in "xy"]

    with Repo.init(str(tmp_path)) as repo:
        for name in names:
            repo.refs[Ref(f"refs/heads/{name}".encode())] = ObjectID(b"0" * 40)

        assert len(repo.refs.keys(Ref(b"refs/heads/"))) == 2
