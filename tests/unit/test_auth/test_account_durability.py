#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_account_durability.py
#  Purpose:      Cover the account durability layer across all persistence modes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Account durability: file-share, dev-direct, auto-merge, prod PR, prod CLI, hydrate.

The layer mirrors a live account change into the deploy repo's governed ``accounts``
class and reports whether the durable copy has caught up. These tests drive a REAL
``GitCrud`` over a tmp local repo (no mocks of the git mechanics) so the routing --
direct commit vs review PR vs CLI fallback -- is exercised end to end.
"""

import itertools
import os
import subprocess
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from dulwich import graph, porcelain
from dulwich.objects import Commit
from dulwich.refs import Ref
from dulwich.repo import Repo
from support.deploy_remote import seeded_remote

from dfe_engine.auth import account_durability as ad
from dfe_engine.auth import breakglass
from dfe_engine.auth.accounts import Account, AccountStore
from dfe_engine.auth.groups import GroupStore
from dfe_engine.gitcrud.auto_merge import set_stored
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo
from tests.support.held_clone import hold
from tests.support.present import present

# A well-formed-looking bcrypt hash: durability compares hash STRINGS, never verifies.
_HASH_A = "$2b$12$" + "A" * 53
_HASH_B = "$2b$12$" + "B" * 53
_HASH_C = "$2b$12$" + "C" * 53

DEV = "local"  # is_dev_posture(): dev/local/test/ci
PROD = "production"


def _gc(tmp_path: Path, sub: str = "deploy") -> GitCrud:
    """A GitCrud over a fresh local-init deploy repo (no remote, no push)."""
    repo = GitopsRepo(local_path=str(tmp_path / sub), repo_url="", push=False)
    return GitCrud(repo)


def _account(username: str = "admin", password_hash: str = _HASH_A) -> Account:
    return Account(username=username, password_hash=password_hash, groups=["dfe-admins"])


def _doc(account: Account) -> dict:
    return account.model_dump(exclude={"username"})


def _publish_seed(gc: GitCrud | None, account: Account) -> None:
    """The boot-time direct commit, as bootstrap_auth makes it."""
    ad.publish_direct(gc, account, summary="seed account")


class _FakeForge:
    """Records PR opens and returns a fixed PR (stands in for Forgejo/GitHub)."""

    def __init__(self) -> None:
        self.opened: list[tuple[str, str]] = []

    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        self.opened.append((head, base))
        return PullRequest(number=7, url="http://forge.local/pr/7", branch=head)


# -- Git-disabled (file share) --------------------------------


def test_disabled_publish_returns_none_and_file_share_state():
    outcome = ad.publish_account(
        None,
        None,
        environment=DEV,
        mode="solo",
        username="admin",
        doc=_doc(_account()),
        summary="reset password",
        actor="admin",
    )
    assert outcome is None
    state = ad.state_from_outcome(None, outcome)
    assert state.enabled is False
    assert state.committed is False  # not in git
    assert state.merged is True  # a file share is already durable
    assert state.pending is None


def test_disabled_steady_state_is_durable(tmp_path):
    store = AccountStore(tmp_path / "accounts")
    store.create("admin", "pw", allow_protected=True)
    state = ad.steady_state(None, store, "admin", environment=DEV, mode="solo")
    assert state == account_durability_file_share()


def account_durability_file_share():
    return ad.AccountGitState(
        enabled=False, auto_merge=False, committed=False, merged=True, pending=None
    )


# -- Dev / solo: direct commit, immediately durable -----------


def test_dev_direct_commit_is_merged(tmp_path):
    gc = _gc(tmp_path)
    outcome = ad.publish_account(
        gc,
        None,
        environment=DEV,
        mode="solo",
        username="admin",
        doc=_doc(_account()),
        summary="reset password",
        actor="admin",
    )
    assert outcome is not None
    assert outcome.changed is True
    assert outcome.review_required is False
    state = ad.state_from_outcome(gc, outcome)
    assert state.enabled is True
    assert state.committed is True
    assert state.merged is True
    assert state.pending is None
    # The account landed on the tracked branch (working tree), not a side branch.
    assert gc.get(ad.ACCOUNTS_CLASS, "admin")["password_hash"] == _HASH_A


def test_dev_autonmerge_flag_reports_auto_merged(tmp_path):
    gc = _gc(tmp_path)
    set_stored(gc, True, "tester")  # commit the auto_merge flag ON
    outcome = ad.publish_account(
        gc,
        None,
        environment=DEV,
        mode="solo",
        username="admin",
        doc=_doc(_account()),
        summary="reset password",
        actor="admin",
    )
    assert outcome is not None
    assert outcome.auto_merged is True
    assert ad.state_from_outcome(gc, outcome).auto_merge is True


# -- Production + team: review PR, pending until merged -------


def test_prod_team_opens_pr_and_is_pending(tmp_path):
    gc = _gc(tmp_path)
    forge = _FakeForge()
    # A base commit must exist before a review branch can fork off it.
    _publish_seed(gc, _account(password_hash=_HASH_A))

    outcome = ad.publish_account(
        gc,
        forge,
        environment=PROD,
        mode="team",
        username="admin",
        doc=_doc(_account(password_hash=_HASH_B)),
        summary="reset password",
        actor="admin",
    )
    assert outcome is not None
    assert outcome.review_required is True
    assert forge.opened, "a PR should have been opened"
    state = ad.state_from_outcome(gc, outcome)
    assert state.committed is True  # committed to the review branch -- saved, not failed
    assert state.merged is False  # but not on main until the PR merges
    assert state.pending is not None
    assert state.pending.pr_url == "http://forge.local/pr/7"
    assert state.pending.command is None  # a forge PR, not the CLI fallback
    # main is untouched: the tracked branch still holds the OLD hash (PR pending).
    assert gc.get(ad.ACCOUNTS_CLASS, "admin")["password_hash"] == _HASH_A


def test_prod_team_no_forge_falls_back_to_cli(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(password_hash=_HASH_A))  # base commit

    outcome = ad.publish_account(
        gc,
        None,
        environment=PROD,
        mode="team",  # no forge configured
        username="admin",
        doc=_doc(_account(password_hash=_HASH_B)),
        summary="reset password",
        actor="admin",
    )
    assert outcome is not None
    assert outcome.review_required is True
    assert outcome.branch  # committed to a review branch, never main
    state = ad.state_from_outcome(gc, outcome)
    assert state.committed is True
    assert state.merged is False
    assert state.pending is not None
    assert state.pending.pr_url is None
    assert state.pending.command is not None
    assert "merge" in state.pending.command
    assert gc.get(ad.ACCOUNTS_CLASS, "admin")["password_hash"] == _HASH_A  # main unchanged


# -- Steady state (setup-status) ------------------------------


def test_steady_state_merged_when_git_matches_live(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    store.put(_account(password_hash=_HASH_A))
    _publish_seed(gc, _account(password_hash=_HASH_A))

    state = ad.steady_state(gc, store, "admin", environment=DEV, mode="solo")
    assert state.enabled is True
    assert state.merged is True


def test_steady_state_unmerged_when_live_hash_ahead(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))  # deploy repo has A
    store.put(_account(password_hash=_HASH_B))  # live store rotated to B

    state = ad.steady_state(gc, store, "admin", environment=DEV, mode="solo")
    assert state.merged is False


def test_steady_state_unmerged_when_not_yet_persisted(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    store.put(_account(password_hash=_HASH_A))  # live only, nothing in the deploy repo
    state = ad.steady_state(gc, store, "admin", environment=DEV, mode="solo")
    assert state.merged is False


def _rotate_to_review_branch(gc: GitCrud, password_hash: str, forge=None):
    """Rotate the admin's hash in production+team, which lands on a review branch."""
    outcome = ad.publish_account(
        gc,
        forge,
        environment=PROD,
        mode="team",
        username="admin",
        doc=_doc(_account(password_hash=password_hash)),
        summary="reset password",
        actor="admin",
    )
    assert outcome is not None
    assert outcome.branch
    return outcome


def test_steady_state_hands_back_the_merge_command_after_a_reload(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))
    outcome = _rotate_to_review_branch(gc, _HASH_B)
    store.put(_account(password_hash=_HASH_B))

    # No write in flight: this is what setup-status reads after the page reloads.
    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team")

    assert state.merged is False
    assert state.pending is not None
    assert state.pending.branch == outcome.branch
    assert state.pending.pr_url is None
    assert f"git merge --no-ff {outcome.branch}" in (state.pending.command or "")


def test_the_same_rotation_sent_again_hands_back_the_branch_it_is_on(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(password_hash=_HASH_A))

    first = _rotate_to_review_branch(gc, _HASH_B)

    assert _rotate_to_review_branch(gc, _HASH_B).branch == first.branch
    assert _rotate_to_review_branch(gc, _HASH_C).branch != first.branch


def test_steady_state_names_only_the_branch_where_a_forge_owns_the_pr(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))
    outcome = _rotate_to_review_branch(gc, _HASH_B, forge=_FakeForge())
    store.put(_account(password_hash=_HASH_B))

    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team", forge=_FakeForge())

    assert state.pending is not None
    assert state.pending.branch == outcome.branch
    assert state.pending.command is None  # the operator merges the PR, not a CLI branch


def test_steady_state_names_the_branch_after_main_went_back_to_the_old_password(
    tmp_path, monkeypatch
):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))
    outcome = _rotate_to_review_branch(gc, _HASH_B)
    later = time.time() + 60
    monkeypatch.setattr(time, "time", lambda: later)
    for password_hash in (_HASH_B, _HASH_A):
        _publish_seed(gc, _account(password_hash=password_hash))
    store.put(_account(password_hash=_HASH_B))

    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team")

    assert state.pending is not None
    assert state.pending.branch == outcome.branch


def test_steady_state_picks_the_branch_that_carries_the_live_hash(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))
    first = _rotate_to_review_branch(gc, _HASH_B)
    second = _rotate_to_review_branch(gc, _HASH_C)

    store.put(_account(password_hash=_HASH_B))
    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team")
    assert state.pending is not None
    assert state.pending.branch == first.branch

    store.put(_account(password_hash=_HASH_C))
    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team")
    assert state.pending is not None
    assert state.pending.branch == second.branch


def test_steady_state_has_no_pending_when_no_branch_carries_the_live_hash(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))
    _rotate_to_review_branch(gc, _HASH_B)
    store.put(_account(password_hash=_HASH_C))  # live moved on, no branch holds it

    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team")

    assert state.merged is False
    assert state.pending is None


def test_steady_state_has_no_pending_once_merged(tmp_path):
    gc = _gc(tmp_path)
    store = AccountStore(tmp_path / "accounts")
    _publish_seed(gc, _account(password_hash=_HASH_A))
    _rotate_to_review_branch(gc, _HASH_B)
    store.put(_account(password_hash=_HASH_A))  # live matches main

    state = ad.steady_state(gc, store, "admin", environment=PROD, mode="team")

    assert state.merged is True
    assert state.pending is None


def test_remote_state_hands_back_the_merge_command_for_an_open_review(tmp_path):
    remote = GitopsRepo(local_path=str(tmp_path / "remote"), repo_url="", push=False)
    _publish_seed(GitCrud(remote), _account(password_hash=_HASH_A))
    branch = porcelain.active_branch(str(remote.path)).decode()
    engine = GitopsRepo(
        local_path=str(tmp_path / "engine"), repo_url=str(remote.path), push=False, branch=branch
    )
    engine_gc = GitCrud(engine)
    outcome = _rotate_to_review_branch(engine_gc, _HASH_B)
    store = AccountStore(tmp_path / "live")
    store.put(_account(password_hash=_HASH_B))

    state = ad.remote_state(engine_gc, store, "admin", environment=PROD, mode="team")

    assert state.merged is False
    assert state.pending is not None
    assert f"git merge --no-ff {outcome.branch}" in (state.pending.command or "")


# -- Hydration + seed -----------------------------------------


def test_hydrate_restores_accounts_from_deploy_repo(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(username="admin", password_hash=_HASH_A))
    _publish_seed(gc, _account(username="kaz", password_hash=_HASH_B))

    fresh = AccountStore(tmp_path / "fresh-accounts")  # empty, as after a rebuild
    assert fresh.list() == []
    restored = ad.hydrate_from_deploy_repo(gc, fresh)

    assert restored == 2
    assert present(fresh.get("admin")).password_hash == _HASH_A
    assert present(fresh.get("kaz")).password_hash == _HASH_B


def test_hydrate_leaves_every_account_where_the_folder_cannot_be_listed(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root lists a directory of any mode")
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(username="kaz", password_hash=_HASH_B))
    live = _live(tmp_path, _account(username="admin", password_hash=_HASH_A))
    folder = gc.repo_path / gc.resource_class(ad.ACCOUNTS_CLASS).directory
    folder.chmod(0)
    try:
        assert ad.hydrate_from_deploy_repo(gc, live) == 0
    finally:
        folder.chmod(0o755)

    assert present(live.get("admin")).password_hash == _HASH_A


def test_hydrate_is_a_noop_when_gitops_disabled(tmp_path):
    fresh = AccountStore(tmp_path / "accounts")
    assert ad.hydrate_from_deploy_repo(None, fresh) == 0


# -- Hydration never moves a session end back -----------------


def _live(tmp_path: Path, account: Account) -> AccountStore:
    store = AccountStore(tmp_path / "live")
    store.put(account)
    return store


def test_hydrate_keeps_a_session_end_the_deploy_repo_lacks(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account())
    live = _live(tmp_path, _account())
    ended = live.end_sessions("admin")

    ad.hydrate_from_deploy_repo(gc, live)

    assert present(live.get("admin")).session_marker() == ended.session_marker()


@pytest.mark.parametrize(
    ("change", "field"),
    [({"enabled": False}, "disabled_at"), ({"blocked": True}, "blocked_at")],
    ids=["disabled", "blocked"],
)
def test_hydrate_keeps_a_disable_or_block_the_deploy_repo_lacks(tmp_path, change, field):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(username="kaz"))
    live = _live(tmp_path, _account(username="kaz"))
    changed = live.update("kaz", **change)

    ad.hydrate_from_deploy_repo(gc, live)

    restored = present(live.get("kaz"))
    assert restored.session_denied() is not None
    assert getattr(restored, field) == getattr(changed, field)


def test_hydrate_takes_the_deploy_repos_later_session_end(tmp_path):
    gc = _gc(tmp_path)
    other_replica = AccountStore(tmp_path / "other-replica")
    other_replica.put(_account())
    other_replica.end_sessions("admin")
    later = other_replica.end_sessions("admin")
    _publish_seed(gc, later)
    live = _live(tmp_path, _account())
    live.end_sessions("admin")

    ad.hydrate_from_deploy_repo(gc, live)

    assert present(live.get("admin")).session_epoch == later.session_epoch


def test_hydrate_ends_every_session_when_the_copies_cannot_be_ordered(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account().model_copy(update={"session_epoch": "durable"}))
    live = _live(tmp_path, _account().model_copy(update={"session_epoch": "live"}))

    ad.hydrate_from_deploy_repo(gc, live)

    assert present(live.get("admin")).session_epoch not in {"durable", "live"}


def test_hydrate_writes_a_later_session_end_back_to_the_deploy_repo(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account())
    live = _live(tmp_path, _account())
    ended = live.end_sessions("admin")

    ad.hydrate_from_deploy_repo(gc, live)
    rebuilt = AccountStore(tmp_path / "rebuilt")
    ad.hydrate_from_deploy_repo(gc, rebuilt)

    assert present(rebuilt.get("admin")).session_marker() == ended.session_marker()


# -- Hydration beside a review on the remote ------------------

_REVIEW = "dfe/governance/account-admin/r1"
_REVIEW_AGAIN = "dfe/governance/account-admin/r2"
_ANOTHER = "dfe/governance/account-admin/r0"
_BAD_DATE = "password_hash: 2020-99-99\n"


class _Deploy:
    """An engine with a changed password on review, and the operators and forge around it.

    Each commit is a minute after the last: dulwich refuses to push some merges of commits
    made in one second.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
        minutes = itertools.count(1_700_000_000, 60)
        for module in ("dulwich.porcelain", "dulwich.worktree"):
            clock = SimpleNamespace(**{**vars(time), "time": lambda: next(minutes)})
            monkeypatch.setattr(f"{module}.time", clock)
        self._tmp = tmp_path
        self.remote, self.branch = seeded_remote(tmp_path)
        self.engine, self.other, self.behind = map(self._clone, ("engine", "other", "behind"))
        self.names = names or ("admin",)
        self.to_main(_HASH_A)
        self.live = _live(tmp_path, _account(password_hash=_HASH_B))
        for name in self.names:
            self.live.put(_account(name, _HASH_B))
        self.review(_REVIEW)

    def _clone(self, name: str) -> GitCrud:
        path = str(self._tmp / name)
        repo = GitopsRepo(local_path=path, repo_url=str(self.remote), branch=self.branch, push=True)
        repo.ensure()
        return GitCrud(repo)

    def to_main(self, password_hash: str) -> None:
        for name in self.names:
            _publish_seed(self.other, _account(name, password_hash))

    def write(self, content: str, **target: str) -> None:
        rel = "governance/rbac/accounts/admin.yaml"
        self.other.repo.publish({rel: content}, "rbac: edit", **target)

    def review(self, ref: str, password_hash: str = _HASH_B) -> None:
        docs = [
            (ad.ACCOUNTS_CLASS, name, _doc(_account(name, password_hash))) for name in self.names
        ]
        self.engine.put_many(docs, "admin", "rbac: change", branch=ref)

    def delete(self) -> None:
        for ref in porcelain.ls_remote(str(self.remote)).refs:
            if ref.startswith(b"refs/heads/dfe/"):
                porcelain.push(str(self.other.repo_path), str(self.remote), b":" + ref)

    def merge(
        self, clone: GitCrud, ref: str, *, keep: bool = False, content: str | None = None
    ) -> None:
        """Merge *ref* into *clone*'s main with a merge commit, and push main.

        With *keep* the merge takes no file from *ref*. *content* is the admin's file in it.
        """
        who, path, head = b"t <t@t>", str(clone.repo_path), Ref(f"refs/heads/{ref}".encode())
        porcelain.fetch(path, str(self.remote))
        theirs = present(porcelain.ls_remote(str(self.remote)).refs[head])
        if keep or content is not None:
            with Repo(path) as repo:
                if content is not None:
                    file = "governance/rbac/accounts/admin.yaml"
                    (Path(path) / file).write_text(content, encoding="utf-8")
                    repo.get_worktree().stage([file])
                repo.get_worktree().commit(b"m", author=who, committer=who, merge_heads=[theirs])
        else:
            porcelain.merge(path, theirs, no_ff=True, author=who, committer=who)
        porcelain.push(path, str(self.remote), f"refs/heads/{self.branch}".encode())

    def commit_behind(self) -> None:
        """Commit on main in a clone that pushes nothing until it has pulled."""
        path = self.behind.repo_path
        porcelain.pull(str(path), str(self.remote), self.branch.encode())
        (path / "note").write_text("x", encoding="utf-8")
        porcelain.add(str(path), paths=[str(path / "note")])
        porcelain.commit(str(path), message=b"note", author=b"t <t@t>", committer=b"t <t@t>")


@pytest.mark.parametrize(
    ("steps", "kept"),
    [
        ("nothing", True),
        ("delete", False),
        ("squash, delete", True),
        ("squash, change main", False),
        ("squash, roll back", False),
        ("squash, delete, roll back", False),
        ("merge", True),
        ("merge, roll back", False),
        ("merge, delete, roll back", False),
        ("change main", True),
        ("change main, delete", False),
        ("change main, roll back", False),
        ("commit behind, squash, roll back, pull behind", False),
        ("commit behind, change main, delete, review again, pull behind", True),
        ("squash, commit behind, change main, delete, review again, pull behind", True),
        (
            "change main, roll back, commit behind, change main, delete, review again, pull behind",
            True,
        ),
        ("another review, merge another and keep main's", True),
        ("another review, end a session on main, merge another and keep main's", True),
        ("another review, merge another and keep main's, delete", False),
        ("commit behind, change main, delete, review again, pull behind and keep its own", False),
        ("another review, merge another unresolved, change main", True),
        ("another review, merge another unresolved, roll back", True),
        ("commit behind, change main, pull behind unresolved, change main", True),
        ("commit behind, change main, roll back, pull behind unresolved, roll back", False),
        ("another review does not load", True),
        ("delete, another review does not load", False),
        ("break main, roll back", True),
        ("empty main, roll back", True),
        ("break main, roll back, delete", False),
        ("break main, squash, roll back", False),
        ("squash and delete during the start", True),
        ("start, squash, delete, fail two looks at main", True),
        ("break main", True),
        ("delete, break main", True),
        ("break main, take the remote away", True),
        ("take the remote away", True),
        ("delete, take the remote away", True),
    ],
)
def test_hydrate_keeps_a_password_only_while_the_remote_has_its_review(
    tmp_path, monkeypatch, audit_events, steps, kept
):
    """This clone's own copy of the review branch is never deleted, and never counts."""
    deploy = _Deploy(tmp_path, monkeypatch)
    engine, live = deploy.engine, deploy.live
    away = tmp_path / "away.git"

    def during_the_start() -> None:
        real = GitopsRepo.review_branch_files

        def later(repo, *args, **kwargs):
            monkeypatch.setattr(GitopsRepo, "review_branch_files", real)
            deploy.to_main(_HASH_B)
            deploy.delete()
            return real(repo, *args, **kwargs)

        monkeypatch.setattr(GitopsRepo, "review_branch_files", later)

    def fail_two_looks() -> None:
        real, answers = GitopsRepo.remote_head, iter([False, False])

        def look(repo):
            if next(answers, True):
                return real(repo)
            raise GitopsRemoteError("timed out")

        monkeypatch.setattr(GitopsRepo, "remote_head", look)

    acts = {
        "nothing": lambda: None,
        "start": lambda: ad.hydrate_from_deploy_repo(engine, live),
        "delete": deploy.delete,
        "squash": lambda: deploy.to_main(_HASH_B),
        "merge": lambda: deploy.merge(deploy.other, _REVIEW),
        "change main": lambda: deploy.to_main(_HASH_C),
        "roll back": lambda: deploy.to_main(_HASH_A),
        "commit behind": deploy.commit_behind,
        "pull behind": lambda: deploy.merge(deploy.behind, deploy.branch),
        "pull behind and keep its own": lambda: deploy.merge(
            deploy.behind, deploy.branch, keep=True
        ),
        "another review": lambda: deploy.review(_ANOTHER, _HASH_C),
        "merge another and keep main's": lambda: deploy.merge(deploy.other, _ANOTHER, keep=True),
        "merge another unresolved": lambda: deploy.merge(deploy.other, _ANOTHER, content=_BAD_DATE),
        "pull behind unresolved": lambda: deploy.merge(
            deploy.behind, deploy.branch, content=_BAD_DATE
        ),
        "end a session on main": lambda: _publish_seed(
            deploy.other, _account().model_copy(update={"session_generation": 3})
        ),
        "review again": lambda: deploy.review(_REVIEW_AGAIN),
        "another review does not load": lambda: deploy.write(_BAD_DATE, branch="dfe/another"),
        "break main": lambda: deploy.write(_BAD_DATE),
        "empty main": lambda: deploy.write("# none\n"),
        "squash and delete during the start": during_the_start,
        "fail two looks at main": fail_two_looks,
        "take the remote away": lambda: deploy.remote.rename(away),
    }
    for step in steps.split(", "):
        acts[step]()

    ad.hydrate_from_deploy_repo(engine, live)

    with Repo(str(engine.repo_path)) as repo:
        assert f"refs/heads/{_REVIEW}".encode() in repo.get_refs()
    assert (present(live.get("admin")).password_hash == _HASH_B) is kept
    broken = "break main" in steps and "roll back" not in steps
    unread = broken or away.exists()
    assert live.unsettled == ({"admin": _HASH_B} if unread else {})
    ad.settle_kept_passwords(engine, live)
    assert bool(live.unsettled) is unread
    if away.exists():
        away.rename(deploy.remote)
        ad.settle_kept_passwords(engine, live)
        assert bool(live.unsettled) is broken
    if broken:
        deploy.to_main(_HASH_A)
        ad.settle_kept_passwords(engine, live)
    if unread:
        settled = _HASH_A if "delete" in steps else _HASH_B
        assert (present(live.get("admin")).password_hash, live.unsettled) == (settled, {})
    skipped = [event for event in audit_events if "does not load" in event["event"]]
    assert len({(event["ref"], event["file"]) for event in skipped}) == len(skipped)
    assert "2020-99-99" not in str(audit_events)


def test_a_start_walks_main_once_for_the_waiting_passwords_and_never_for_another(
    tmp_path, monkeypatch
):
    """The one open review holds all three passwords, and each finds its merge base."""
    deploy = _Deploy(tmp_path, monkeypatch, "admin", "bob", "kaz")
    for number in range(4):
        deploy.review(f"dfe/governance/account-admin/old-{number}", f"$2b$12${number}" + "D" * 52)
    commits = []
    for number in range(5):
        deploy.other.repo.publish({"note": str(number)}, "note")
        commits.append(present(deploy.other.head_revision()).encode())
    reads = Counter[bytes]()
    real = Repo.__getitem__

    def counted(repo, name):
        reads[bytes(name)] += 1
        return real(repo, name)

    compared = []
    find = graph.find_merge_base
    monkeypatch.setattr(
        graph, "find_merge_base", lambda repo, ids: compared.append(ids[0]) or find(repo, ids)
    )

    ad.hydrate_from_deploy_repo(deploy.engine, deploy.live)
    monkeypatch.setattr(Repo, "__getitem__", counted)
    compared.clear()
    ad.hydrate_from_deploy_repo(deploy.engine, deploy.live)

    assert {account.password_hash for account in deploy.live.list()} == {_HASH_B}
    assert reads[commits[2]] == 1
    assert (len(compared), len(set(compared))) == (3, 1)


def test_a_start_leaves_a_live_account_file_that_does_not_load(tmp_path):
    gc = _gc(tmp_path)
    for name in ("admin", "kaz"):
        _publish_seed(gc, _account(name))
    live = AccountStore(tmp_path / "live")
    live.put(_account("kaz"))
    path = tmp_path / "live" / "kaz.yaml"
    path.write_text(_BAD_DATE, encoding="utf-8")

    assert ad.hydrate_from_deploy_repo(gc, live) == 1

    assert path.read_text(encoding="utf-8") == _BAD_DATE


def test_a_start_passes_over_a_file_whose_name_no_account_can_have(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account())
    gc.repo.publish({"governance/rbac/accounts/_draft.yaml": f"password_hash: {_HASH_A}\n"}, "x")
    live = AccountStore(tmp_path / "live")

    assert ad.hydrate_from_deploy_repo(gc, live) == 1
    assert [account.username for account in live.list()] == ["admin"]


@pytest.mark.parametrize(
    "broken",
    [
        b"enabled: true\n",
        f"password_hash: {_HASH_B}\ngroups: 7\n".encode(),
        b'password_hash: "$2b$12$\xff"\n',
        b"# none\n",
    ],
    ids=["no-hash", "bad-groups", "not-utf-8", "no-content"],
)
def test_a_kept_password_waits_until_the_whole_account_file_loads(tmp_path, broken):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account())
    rel = "governance/rbac/accounts/admin.yaml"
    (gc.repo_path / rel).write_bytes(broken)
    porcelain.add(str(gc.repo_path), paths=[str(gc.repo_path / rel)])
    porcelain.commit(str(gc.repo_path), message=b"edit", author=b"t <t@t>", committer=b"t <t@t>")
    live = _live(tmp_path, _account())

    ad.hydrate_from_deploy_repo(gc, live)
    ad.settle_kept_passwords(gc, live)
    kept = (present(live.get("admin")).password_hash, dict(live.unsettled))
    gc.repo.publish({rel: f"password_hash: {_HASH_B}\n"}, "repair")
    ad.settle_kept_passwords(gc, live)

    assert kept == (_HASH_A, {"admin": _HASH_A})
    assert (present(live.get("admin")).password_hash, live.unsettled) == (_HASH_B, {})


@pytest.mark.parametrize("settling", [False, True], ids=["start", "settle"])
@pytest.mark.parametrize("change", ["reset", "sign_out"])
def test_an_account_changed_while_its_password_is_read_keeps_the_change(
    tmp_path, monkeypatch, change, settling
):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(password_hash=_HASH_B))
    live = _live(tmp_path, _account())
    name = "password_on_main" if settling else "password_at_start"
    read = getattr(ad, name)

    def meanwhile(*args):
        found = read(*args)
        if change == "reset":
            live.reset_password("admin", "Correct-Horse-Battery-9")
        else:
            live.end_sessions("admin")
        return found

    monkeypatch.setattr(ad, name, meanwhile)
    if settling:
        live.unsettled["admin"] = _HASH_A
        ad.settle_kept_passwords(gc, live)
    else:
        ad.hydrate_from_deploy_repo(gc, live)

    account = present(live.get("admin"))
    assert account.session_generation > _account().session_generation
    if change == "reset":
        assert live.verify_password("admin", "Correct-Horse-Battery-9")
    else:
        assert account.password_hash == _HASH_B


def test_a_review_of_another_setting_does_not_hold_back_the_breakglass_password(tmp_path):
    gc = _gc(tmp_path)
    file = breakglass.PASSWORD_FILE.path(gc)
    section = "breakglass:\n  password_hash: {}\n"
    gc.repo.publish({file: section.format(_HASH_A)}, "set")
    tokens = f"{section.format(_HASH_A)}recovery_tokens: {{}}\n"
    gc.repo.publish({file: tokens}, "tokens", branch="dfe/governance/tokens")
    gc.repo.publish({file: section.format(_HASH_B)}, "rotate")
    live = _breakglass_live(tmp_path, _HASH_A)

    breakglass.seed(live, GroupStore(tmp_path / "groups"), gc, "")

    assert present(live.get("breakglass")).password_hash == _HASH_B


# -- A session end reaches the deploy repo --------------------


def test_a_session_end_is_committed_onto_the_deploy_repos_copy(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account())
    ended = _live(tmp_path, _account()).end_sessions("admin")

    ad.publish_session_end(gc, ended, actor="admin")

    rebuilt = AccountStore(tmp_path / "rebuilt")
    ad.hydrate_from_deploy_repo(gc, rebuilt)
    assert present(rebuilt.get("admin")).session_marker() == ended.session_marker()


def test_a_session_end_leaves_the_rest_of_the_deploy_repos_copy_alone(tmp_path):
    # A password change still under review stays under review: only the session state
    # goes straight to main.
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(password_hash=_HASH_A))
    ended = _live(tmp_path, _account(password_hash=_HASH_B)).end_sessions("admin")

    ad.publish_session_end(gc, ended, actor="admin")

    doc = gc.get(ad.ACCOUNTS_CLASS, "admin")
    assert doc["password_hash"] == _HASH_A
    assert doc["session_epoch"] == ended.session_epoch


def test_a_session_end_commits_nothing_for_an_account_the_deploy_repo_lacks(tmp_path):
    gc = _gc(tmp_path)
    ended = _live(tmp_path, _account(username="alice")).end_sessions("alice")

    ad.publish_session_end(gc, ended, actor="alice")

    assert gc.list(ad.ACCOUNTS_CLASS) == []


def test_publish_direct_persists_the_account(tmp_path):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(password_hash=_HASH_A))
    assert gc.get(ad.ACCOUNTS_CLASS, "admin")["password_hash"] == _HASH_A


def _publish_routed(gc: GitCrud, account: Account) -> None:
    ad.publish_account(
        gc,
        None,
        environment=DEV,
        mode="solo",
        username=account.username,
        doc=_doc(account),
        summary="reset password",
        actor="kaz",
    )


@pytest.mark.parametrize("publish", [_publish_seed, _publish_routed])
def test_an_account_change_lands_on_a_held_clone(tmp_path, publish):
    gc = _gc(tmp_path)
    _publish_seed(gc, _account(password_hash=_HASH_A))
    hold(gc.repo, {"elsewhere.yaml": "x: 1\n"})

    publish(gc, _account(password_hash=_HASH_B))

    assert gc.get(ad.ACCOUNTS_CLASS, "admin")["password_hash"] == _HASH_B
    assert not (tmp_path / "deploy" / "elsewhere.yaml").exists()


def test_publish_direct_noop_when_disabled():
    _publish_seed(None, _account())  # must not raise


def test_publish_direct_carries_the_summary_and_actor_into_the_commit(tmp_path):
    gc = _gc(tmp_path)
    ad.publish_direct(gc, _account(), summary="retire the bootstrap admin", actor="kaz")
    repo = Repo(str(tmp_path / "deploy"))
    head = repo[repo.head()]
    repo.close()
    assert isinstance(head, Commit)
    message = head.message.decode("utf-8")
    assert "retire the bootstrap admin" in message
    assert "kaz" in message


# -- Remote merge poll (step 2 of the review-PR path) ---------


def test_remote_state_file_share_when_disabled(tmp_path):
    store = AccountStore(tmp_path / "accounts")
    store.put(_account())
    state = ad.remote_state(None, store, "admin", environment=DEV, mode="solo")
    assert state.enabled is False
    assert state.merged is True


def test_remote_state_uses_working_tree_when_no_remote(tmp_path):
    gc = _gc(tmp_path)  # local-init repo, no remote -> the working tree is the truth
    store = AccountStore(tmp_path / "accounts")
    store.put(_account(password_hash=_HASH_A))
    _publish_seed(gc, _account(password_hash=_HASH_A))
    assert ad.remote_state(gc, store, "admin", environment=DEV, mode="solo").merged is True
    store.put(_account(password_hash=_HASH_B))
    assert ad.remote_state(gc, store, "admin", environment=DEV, mode="solo").merged is False


def test_remote_state_flips_merged_when_remote_catches_up(tmp_path):
    # A remote deploy repo with the admin persisted at hash A.
    remote = GitopsRepo(local_path=str(tmp_path / "remote"), repo_url="", push=False)
    remote_gc = GitCrud(remote)
    _publish_seed(remote_gc, _account(password_hash=_HASH_A))
    branch = porcelain.active_branch(str(remote.path)).decode()

    # The engine clones that remote.
    engine = GitopsRepo(
        local_path=str(tmp_path / "engine"), repo_url=str(remote.path), push=False, branch=branch
    )
    engine_gc = GitCrud(engine)

    # The engine rotated the password to B and opened a PR. Remote main still has A.
    store = AccountStore(tmp_path / "live")
    store.put(_account(password_hash=_HASH_B))
    pending = ad.remote_state(engine_gc, store, "admin", environment=PROD, mode="team")
    assert pending.enabled is True
    assert pending.committed is True  # the rotation is committed to the PR branch
    assert pending.merged is False  # just not merged to remote main yet

    # The operator merges the PR: remote main advances to B.
    _publish_seed(remote_gc, _account(password_hash=_HASH_B))
    confirmed = ad.remote_state(engine_gc, store, "admin", environment=PROD, mode="team")
    assert confirmed.merged is True


def test_read_remote_file_none_without_remote(tmp_path):
    repo = GitopsRepo(local_path=str(tmp_path / "local"), repo_url="", push=False)
    assert repo.has_remote is False
    assert repo.read_remote_file("governance/rbac/accounts/admin.yaml") is None


# -- Local admin gating (only the admin's doc is git-persisted) -----


def test_is_local_admin_matches_the_admin(monkeypatch):
    # The configured name is REQUIRED: an empty string is the built-in default.
    assert ad.is_local_admin("admin", "") is True
    assert ad.is_local_admin("alice", "") is False
    # breakglass keeps a hash in the governance settings, not an account doc.
    assert ad.is_local_admin("breakglass", "") is False


def test_is_local_admin_follows_the_configured_admin_name():
    # DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME renames the admin. Without the name threaded
    # through, the renamed account loses its git-durability path entirely.
    assert ad.is_local_admin("root", "root") is True
    assert ad.is_local_admin("admin", "root") is False


# -- breakglass: one hash in the governance settings ----------


def _breakglass_live(tmp_path: Path, password_hash: str) -> AccountStore:
    store = AccountStore(tmp_path / "live")
    store.put(_account(username=breakglass.USERNAME, password_hash=password_hash))
    return store


def test_breakglass_hash_without_gitops_is_a_no_op():
    outcome = ad.publish_breakglass_hash(
        None, None, environment=DEV, mode="solo", digest=_HASH_B, summary="x", actor="a"
    )
    assert outcome is None
    assert ad.state_from_outcome(None, outcome) == account_durability_file_share()


def test_breakglass_hash_commits_straight_to_main_in_dev(tmp_path):
    gc = _gc(tmp_path)
    breakglass.mint_hash(gc, "first-boot-password")

    outcome = ad.publish_breakglass_hash(
        gc, None, environment=DEV, mode="solo", digest=_HASH_B, summary="reset", actor="kay"
    )

    assert outcome is not None
    assert outcome.review_required is False
    assert breakglass.stored_hash(gc) == _HASH_B
    state = ad.breakglass_state(
        gc, _breakglass_live(tmp_path, _HASH_B), environment=DEV, mode="solo"
    )
    assert (state.enabled, state.committed, state.merged) == (True, True, True)


@pytest.mark.parametrize("mint_password", ["", "first-boot-password"])
@pytest.mark.parametrize("broken", [_BAD_DATE, "breakglass: off\n", "[]\n"])
def test_a_breakglass_password_behind_a_broken_file_with_no_hash_settles_once_it_is_repaired(
    tmp_path, broken, mint_password
):
    gc = _gc(tmp_path)
    file = breakglass.PASSWORD_FILE.path(gc)
    for content in ("admin_retired: false\n", broken):
        gc.repo.publish({file: content}, "edit")
    live = _breakglass_live(tmp_path, _HASH_A)

    breakglass.seed(live, GroupStore(tmp_path / "groups"), gc, mint_password)
    ad.settle_kept_passwords(gc, live)
    kept = present(live.get("breakglass")).password_hash
    gc.repo.publish({file: f"breakglass:\n  password_hash: {_HASH_B}\n"}, "repair")
    ad.settle_kept_passwords(gc, live)

    assert (kept, present(live.get("breakglass")).password_hash) == (_HASH_A, _HASH_B)
    assert live.unsettled == {}


def test_breakglass_hash_waits_on_a_pr_in_production_team(tmp_path):
    gc = _gc(tmp_path)
    breakglass.mint_hash(gc, "first-boot-password")
    before = breakglass.stored_hash(gc)
    forge = _FakeForge()

    outcome = ad.publish_breakglass_hash(
        gc, forge, environment=PROD, mode="team", digest=_HASH_B, summary="reset", actor="kay"
    )

    assert outcome is not None
    assert outcome.review_required is True
    assert forge.opened
    state = ad.state_from_outcome(gc, outcome)
    assert state.pending is not None
    assert state.pending.pr_url == "http://forge.local/pr/7"
    # main keeps the old hash until the review merges.
    assert breakglass.stored_hash(gc) == before
    live = _breakglass_live(tmp_path, _HASH_B)
    assert ad.breakglass_state(gc, live, environment=PROD, mode="team").merged is False


def test_breakglass_hash_without_a_forge_hands_back_the_merge_command(tmp_path):
    gc = _gc(tmp_path)
    breakglass.mint_hash(gc, "first-boot-password")
    before = breakglass.stored_hash(gc)

    outcome = ad.publish_breakglass_hash(
        gc, None, environment=PROD, mode="team", digest=_HASH_B, summary="reset", actor="kay"
    )

    assert outcome is not None
    assert outcome.branch
    state = ad.state_from_outcome(gc, outcome)
    assert state.pending is not None
    assert state.pending.pr_url is None
    assert f"git merge --no-ff {outcome.branch}" in (state.pending.command or "")
    assert breakglass.stored_hash(gc) == before


@pytest.mark.parametrize(
    "checked_out",
    ["main", "master"],
    ids=["tracked-branch", "an-older-init-on-another"],
)
def test_the_merge_command_of_a_local_repo_names_the_branch_it_is_on(tmp_path, checked_out):
    path = tmp_path / "engine"
    Repo.init(str(path), mkdir=True, default_branch=checked_out.encode()).close()
    gc = GitCrud(GitopsRepo(local_path=str(path), repo_url="", branch="main", push=False))
    _publish_seed(gc, _account(password_hash=_HASH_A))
    pending = present(ad.state_from_outcome(gc, _rotate_to_review_branch(gc, _HASH_B)).pending)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "operator",
        "GIT_AUTHOR_EMAIL": "operator@example.com",
        "GIT_COMMITTER_NAME": "operator",
        "GIT_COMMITTER_EMAIL": "operator@example.com",
    }

    subprocess.run(["sh", "-c", present(pending.command)], cwd=path, env=env, check=True)

    on_main = path / "governance" / "rbac" / "accounts" / "admin.yaml"
    assert _HASH_B in on_main.read_text(encoding="utf-8")


def test_breakglass_state_follows_the_remote(tmp_path):
    remote = GitopsRepo(local_path=str(tmp_path / "remote"), repo_url="", push=False)
    remote_gc = GitCrud(remote)
    remote_gc.set_key(breakglass.CLASS, breakglass.NAME, breakglass.KEY_HASH, _HASH_A, "seed")
    branch = porcelain.active_branch(str(remote.path)).decode()
    engine = GitopsRepo(
        local_path=str(tmp_path / "engine"), repo_url=str(remote.path), push=False, branch=branch
    )
    engine_gc = GitCrud(engine)
    live = _breakglass_live(tmp_path, _HASH_B)

    assert ad.breakglass_state(engine_gc, live, environment=PROD, mode="team").merged is False

    # The operator merges the review: remote main now carries the new hash.
    remote_gc.set_key(breakglass.CLASS, breakglass.NAME, breakglass.KEY_HASH, _HASH_B, "merge")
    assert ad.breakglass_state(engine_gc, live, environment=PROD, mode="team").merged is True


def test_not_git_backed_state_is_durable():
    state = ad.not_git_backed_state()
    assert state.enabled is False
    assert state.committed is False  # not in git, durable in its own store
    assert state.merged is True
    assert state.pending is None


@pytest.mark.parametrize("request_id", ["", "rq-(2)"], ids=["minted", "needs-quoting"])
def test_the_merge_command_lands_the_change_from_a_fresh_clone(tmp_path, request_id):
    """A clone made after the review holds the branch as ``origin/<branch>`` alone."""
    remote, branch = seeded_remote(tmp_path)
    repo = GitopsRepo(
        local_path=str(tmp_path / "engine"), repo_url=str(remote), branch=branch, push=True
    )
    repo.ensure()
    gc = GitCrud(repo)
    _publish_seed(gc, _account(password_hash=_HASH_A))
    outcome = ad.publish_account(
        gc,
        None,
        environment=PROD,
        mode="team",
        username="admin",
        doc=_doc(_account(password_hash=_HASH_B)),
        summary="reset password",
        actor="admin",
        request_id=request_id,
    )
    pending = present(ad.state_from_outcome(gc, outcome).pending)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "operator",
        "GIT_AUTHOR_EMAIL": "operator@example.com",
        "GIT_COMMITTER_NAME": "operator",
        "GIT_COMMITTER_EMAIL": "operator@example.com",
    }
    clone = tmp_path / "operator"
    subprocess.run(["git", "clone", str(remote), str(clone)], env=env, check=True)

    subprocess.run(["sh", "-c", present(pending.command)], cwd=clone, env=env, check=True)

    on_main = repo.read_remote_file("governance/rbac/accounts/admin.yaml")
    assert _HASH_B in present(on_main)
