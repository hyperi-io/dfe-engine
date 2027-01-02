#  Project:      dfe-engine
#  File:         tests/unit/test_cli_auto/test_local_breakglass.py
#  Purpose:      End-to-end tests for the `dfe local` break-glass command group
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""``dfe local`` break-glass CRUD - exercised end to end against a REAL git repo.

No mocks: each test seeds a real dulwich gitops clone in ``tmp_path`` (a helm-vars
overlay + a versioned ch-tiers envelope), drives the click commands with ``--repo``
pointed at it, and asserts on the real commit history / working tree. Covers the
break-glass marking (subject prefix + trailers), the required-reason rule, the
guard confirm, the audit-log flag, and revert/rm/restore/grep.
"""

import io
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from dulwich import porcelain
from dulwich.diff_tree import tree_changes
from dulwich.objects import Commit
from dulwich.refs import Ref
from dulwich.repo import Repo
from typer.testing import CliRunner

from dfe_engine.appmgmt import appconfig, instances, routing
from dfe_engine.cli.auto.local import local_app
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.orgs.ingest_credentials import (
    IngestCredential,
    RelayScope,
    RelayWrites,
)
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.settings import get_settings, reset_settings
from dfe_engine.source.registry import SourceRegistry, read_tenancy_from
from tests.support.deploy_remote import edit_branch
from tests.support.killed_write import kill_a_write

_HELM = "keda:\n  minReplicas: 1\n  maxReplicas: 5\nother: keep\n"
_HELM_KEDA_DISABLED = "keda:\n  enabled: false\n  minReplicaCount: 1\n  maxReplicaCount: 5\nreplicaCount: 3\nother: keep\n"
_TIER = (
    "current: 2\n"
    "deployed: null\n"
    "status: published\n"
    "draft: null\n"
    "versions:\n"
    "  1:\n"
    "    by: seed\n"
    "    message: v1\n"
    "    spec:\n"
    "      max_rows: 100\n"
    "  2:\n"
    "    by: seed\n"
    "    message: v2\n"
    "    spec:\n"
    "      max_rows: 200\n"
)


@pytest.fixture(autouse=True)
def _hermetic_gitops(monkeypatch):
    """Keep get_settings() offline + default: clear any DFE_ENGINE_GITOPS_* + reset cache.

    ``load_settings`` re-reads ``.env`` with ``override=False``, so deleting
    ``DFE_ENGINE_GITOPS_REPO_URL`` lets the local dotenv put it back and ``dfe local
    push`` tries a real remote. An empty value stays empty.
    """
    for key in list(os.environ):
        if key.startswith("DFE_ENGINE_GITOPS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DFE_ENGINE_GITOPS_REPO_URL", "")
    reset_settings()
    yield
    reset_settings()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A real gitops clone: a helmvars overlay + a versioned ch_tiers envelope."""
    porcelain.init(str(tmp_path))
    values = tmp_path / "values"
    values.mkdir()
    (values / "receiver-default.yaml").write_text(_HELM)
    tiers = tmp_path / "governance" / "ch" / "tiers"
    tiers.mkdir(parents=True)
    (tiers / "gold.yaml").write_text(_TIER)
    porcelain.add(
        str(tmp_path),
        paths=[str(values / "receiver-default.yaml"), str(tiers / "gold.yaml")],
    )
    porcelain.commit(
        str(tmp_path),
        message=b"seed: fixtures",
        author=b"seed <seed@example.com>",
        committer=b"seed <seed@example.com>",
    )
    return tmp_path


@pytest.fixture
def repo_keda_disabled(tmp_path: Path) -> Path:
    """A gitops clone whose stored doc already disables KEDA with replicaCount set.

    This document is valid under the KEDA rule (keda.enabled: false hands the
    replica count back to the deployment), so it is the shape needed to prove a
    write to an unrelated path is checked against the document it leaves behind.
    """
    porcelain.init(str(tmp_path))
    values = tmp_path / "values"
    values.mkdir()
    (values / "receiver-default.yaml").write_text(_HELM_KEDA_DISABLED)
    porcelain.add(str(tmp_path), paths=[str(values / "receiver-default.yaml")])
    porcelain.commit(
        str(tmp_path),
        message=b"seed: fixtures",
        author=b"seed <seed@example.com>",
        committer=b"seed <seed@example.com>",
    )
    return tmp_path


def _run(repo: Path, args: list[str], **kwargs):
    return CliRunner().invoke(local_app, [*args, "--repo", str(repo)], **kwargs)


def _head_message(repo: Path) -> str:
    with Repo(str(repo)) as r:
        head = r[r.head()]
        assert isinstance(head, Commit)
        return head.message.decode()


# --- read commits ------------------------------------------------------------


def test_classes_lists_registry(repo: Path):
    result = _run(repo, ["classes"])
    assert result.exit_code == 0, result.output
    assert "helmvars" in result.output
    assert "ch_tiers" in result.output


def test_ls_and_get(repo: Path):
    ls = _run(repo, ["ls", "helmvars"])
    assert ls.exit_code == 0, ls.output
    assert "receiver-default" in ls.output

    got = _run(repo, ["get", "helmvars", "receiver-default", "--path", "keda.maxReplicas"])
    assert got.exit_code == 0, got.output
    assert got.output.strip() == "5"


def test_grep_finds_term(repo: Path):
    result = _run(repo, ["grep", "maxReplicas"])
    assert result.exit_code == 0, result.output
    assert "receiver-default.yaml" in result.output


def test_versions_lists_published(repo: Path):
    result = _run(repo, ["versions", "ch_tiers", "gold"])
    assert result.exit_code == 0, result.output
    assert "1" in result.output.split()
    assert "2" in result.output.split()


# --- break-glass marking + guard ---------------------------------------------


def test_set_writes_break_glass_commit(repo: Path):
    result = _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "keda.maxReplicas",
            "0",
            "--reason",
            "rogue pod",
            "--yes",
            "--no-push",
        ],
    )
    assert result.exit_code == 0, result.output

    # The value landed via GitCrud.
    got = _run(repo, ["get", "helmvars", "receiver-default", "--path", "keda.maxReplicas"])
    assert got.output.strip() == "0"

    # The commit is unmistakably break-glass (subject prefix + all three trailers).
    msg = _head_message(repo)
    assert msg.startswith("[BREAK-GLASS] ")
    assert msg.splitlines()[0].startswith("[BREAK-GLASS] cfg(receiver-default):")
    assert "DFE-Break-Glass: true" in msg
    assert "DFE-Actor:" in msg
    assert "DFE-Reason: rogue pod" in msg


def test_set_requires_reason_non_interactive(repo: Path):
    result = _run(
        repo,
        ["set", "helmvars", "receiver-default", "keda.maxReplicas", "0", "--yes", "--no-push"],
    )
    assert result.exit_code != 0
    assert "reason is required" in result.output


def test_guard_confirm_yes_proceeds(repo: Path):
    # No --yes: the default y/N confirm runs. Feed "y".
    result = _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "keda.maxReplicas",
            "0",
            "--reason",
            "outage",
            "--no-push",
        ],
        input="y\n",
    )
    assert result.exit_code == 0, result.output
    assert "writing to" in result.output
    assert _head_message(repo).startswith("[BREAK-GLASS] ")


def test_guard_confirm_abort_no_write(repo: Path):
    result = _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "keda.maxReplicas",
            "0",
            "--reason",
            "outage",
            "--no-push",
        ],
        input="n\n",
    )
    assert result.exit_code != 0
    # Nothing was committed - HEAD is still the seed commit.
    assert _head_message(repo).startswith("seed:")


def test_safety_guard_steers_but_can_override(repo: Path):
    # replicaCount is KEDA-owned - the SAME validate_result the API runs flags it.
    # Break-glass shows the steer (use keda.minReplicaCount/maxReplicaCount) but --yes overrides.
    result = _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "replicaCount",
            "0",
            "--reason",
            "rogue pod",
            "--yes",
            "--no-push",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "safety:" in result.output
    assert "keda.minReplicaCount/maxReplicaCount" in result.output  # the persona steer
    # Overridden -> the value was written despite the warning.
    assert _head_message(repo).startswith("[BREAK-GLASS]")


def test_safety_guard_reads_every_leaf_of_a_map_value(repo: Path):
    result = _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "image",
            '{"tag": "latest"}',
            "--reason",
            "x",
            "--no-push",
        ],
        input="n\n",  # decline "Override this safety guard?"
    )
    assert result.exit_code != 0
    assert "safety: unpinned/floating image ref at image.tag" in result.output
    assert _head_message(repo).startswith("seed:")  # nothing committed


def test_safety_guard_decline_aborts(repo: Path):
    # No --yes: declining the safety override aborts before anything is committed.
    result = _run(
        repo,
        ["set", "helmvars", "receiver-default", "replicaCount", "0", "--reason", "x", "--no-push"],
        input="n\n",  # decline "Override this safety guard?"
    )
    assert result.exit_code != 0
    assert _head_message(repo).startswith("seed:")  # nothing committed


def test_safety_guard_checks_the_resulting_document(repo_keda_disabled: Path):
    # Stored doc already disables KEDA with replicaCount set (valid). Re-enabling
    # keda.enabled names no refused leaf on its own path -- only the resulting doc does.
    result = _run(
        repo_keda_disabled,
        [
            "set",
            "helmvars",
            "receiver-default",
            "keda.enabled",
            "true",
            "--reason",
            "re-enable autoscaling",
            "--yes",
            "--no-push",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "safety:" in result.output
    assert "replicaCount" in result.output


def test_unset_warns_when_the_revert_hands_the_count_back_to_keda(repo_keda_disabled: Path):
    # The API's DELETE refuses this revert. break-glass names it and lets --yes through.
    result = _run(
        repo_keda_disabled,
        [
            "unset",
            "helmvars",
            "receiver-default",
            "keda.enabled",
            "--reason",
            "re-enable autoscaling",
            "--yes",
            "--no-push",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "safety: replicaCount is owned by KEDA" in result.output
    assert _head_message(repo_keda_disabled).startswith("[BREAK-GLASS] ")


def test_unset_declined_at_the_safety_guard_commits_nothing(repo_keda_disabled: Path):
    result = _run(
        repo_keda_disabled,
        ["unset", "helmvars", "receiver-default", "keda.enabled", "--reason", "x", "--no-push"],
        input="n\n",  # decline "Override this safety guard?"
    )
    assert result.exit_code != 0
    assert _head_message(repo_keda_disabled).startswith("seed:")


def test_an_unrelated_set_over_a_stored_violation_only_notes_it(repo: Path):
    # The seeded overlay already carries a count KEDA owns. A dial write elsewhere is
    # not the write that broke it, so there is nothing to override.
    _run(
        repo,
        ["set", "helmvars", "receiver-default", "replicaCount", "2"]
        + ["--reason", "seed a violation", "--yes", "--no-push"],
    )
    result = _run(
        repo,
        ["set", "helmvars", "receiver-default", "keda.maxReplicas", "4", "--reason", "x"]
        + ["--no-push"],
        input="y\n",  # the write confirm, no safety prompt precedes it
    )
    assert result.exit_code == 0, result.output
    assert "Override this safety guard?" not in result.output
    assert "already breaks a rule, left as it is" in result.output


def test_log_flags_break_glass(repo: Path):
    _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "keda.maxReplicas",
            "0",
            "--reason",
            "rogue pod",
            "--yes",
            "--no-push",
        ],
    )
    result = _run(repo, ["log"])
    assert result.exit_code == 0, result.output
    assert "!! BREAK-GLASS" in result.output


# --- mutating ops ------------------------------------------------------------


def test_unset_removes_key(repo: Path):
    result = _run(
        repo,
        [
            "unset",
            "helmvars",
            "receiver-default",
            "keda.maxReplicas",
            "--reason",
            "revert dial",
            "--yes",
            "--no-push",
        ],
    )
    assert result.exit_code == 0, result.output
    got = _run(repo, ["get", "helmvars", "receiver-default", "--path", "keda.maxReplicas"])
    assert got.exit_code != 0  # key is gone
    assert _head_message(repo).startswith("[BREAK-GLASS] ")


def test_revert_undoes_a_commit(repo: Path):
    setres = _run(
        repo,
        [
            "set",
            "helmvars",
            "receiver-default",
            "keda.maxReplicas",
            "0",
            "--reason",
            "rogue pod",
            "--yes",
            "--no-push",
        ],
    )
    assert setres.exit_code == 0, setres.output
    with Repo(str(repo)) as r:
        bad_sha = r.head().decode()

    rev = _run(repo, ["revert", bad_sha, "--reason", "undo the scale", "--yes", "--no-push"])
    assert rev.exit_code == 0, rev.output

    got = _run(repo, ["get", "helmvars", "receiver-default", "--path", "keda.maxReplicas"])
    assert got.output.strip() == "5"  # back to the seeded value
    msg = _head_message(repo)
    assert msg.startswith("[BREAK-GLASS] ")
    assert "revert" in msg.splitlines()[0]


def test_revert_refuses_an_object_that_is_not_a_commit(repo: Path):
    """A tree id is a real object but not a commit, so it is refused by name, not traced."""
    with Repo(str(repo)) as r:
        head = r[r.head()]
        assert isinstance(head, Commit)
        tree_sha = head.tree.decode()

    rev = _run(repo, ["revert", tree_sha, "--reason", "wrong id", "--yes", "--no-push"])

    assert rev.exit_code != 0
    assert f"not a commit: {tree_sha}" in rev.output
    assert isinstance(rev.exception, SystemExit)


def test_revert_shows_the_later_changes_it_takes_out(repo: Path):
    _break_glass_set(repo, "0")
    with Repo(str(repo)) as r:
        older = r.head().decode()
    later = ["set", "helmvars", "receiver-default", "other", "later-value"]
    assert _run(repo, [*later, "--reason", "r", "--yes", "--no-push"]).exit_code == 0

    reverted = _run(repo, ["revert", older, "--reason", "r", "--yes", "--no-push"])

    assert reverted.exit_code == 0, reverted.output
    assert "-other: later-value" in reverted.output


def test_a_write_refuses_a_clone_with_other_changes_staged(repo: Path):
    (repo / "values" / "other.yaml").write_text("x: 1\n")
    porcelain.add(str(repo), paths=[str(repo / "values" / "other.yaml")])

    args = ["set", "helmvars", "receiver-default", "other", "x", "--reason", "r", "--yes"]
    result = _run(repo, [*args, "--no-push"])

    assert result.exit_code == 1
    assert "values/other.yaml" in result.output
    assert _head_message(repo).startswith("seed:")


def test_the_remote_is_shown_without_its_credentials(repo: Path, monkeypatch):
    monkeypatch.setenv("DFE_ENGINE_GITOPS_REPO_URL", "https://bot:hunter2@127.0.0.1:1/x.git")
    reset_settings()
    args = ["set", "helmvars", "receiver-default", "other", "x", "--reason", "r", "--yes"]
    result = _run(repo, [*args, "--no-push"])

    assert result.exit_code == 0, result.output
    assert "127.0.0.1:1/x.git" in result.output
    assert "hunter2" not in result.output


def test_rm_deletes_resource(repo: Path):
    result = _run(
        repo,
        ["rm", "helmvars", "receiver-default", "--reason", "remove overlay", "--yes", "--no-push"],
    )
    assert result.exit_code == 0, result.output
    ls = _run(repo, ["ls", "helmvars"])
    assert "receiver-default" not in ls.output
    assert _head_message(repo).startswith("[BREAK-GLASS] ")


def test_rm_of_a_source_a_site_writes_says_why(repo: Path, compose: Path):
    orgs = OrgRegistry(compose / "orgs")
    orgs.create("acme")
    writes = [RelayWrites(org="acme", sources=["dns"])]
    orgs.ingest_credentials.put(
        IngestCredential(
            name="north",
            org="acme",
            listeners=["http"],
            relay=RelayScope(writes=writes),
        )
    )
    sources = repo / "config" / "sources"
    sources.mkdir(parents=True)
    stored = sources / "dns.yaml"
    stored.write_text("source: dns\nmatch:\n  field: _source\n  value: dns\n")
    porcelain.add(str(repo), paths=[str(stored)])
    porcelain.commit(
        str(repo), message=b"seed: dns", author=b"s <s@example.com>", committer=b"s <s@example.com>"
    )

    result = _run(repo, ["rm", "sources", "dns", "--reason", "gone", "--yes", "--no-push"])

    assert result.exit_code != 0
    assert "A site writes to source 'dns'" in result.output
    assert isinstance(result.exception, SystemExit)
    assert stored.exists()


def test_restore_rolls_back_version(repo: Path):
    result = _run(
        repo,
        ["restore", "ch_tiers", "gold", "1", "--reason", "bad tier", "--yes", "--no-push"],
    )
    assert result.exit_code == 0, result.output
    got = _run(repo, ["get", "ch_tiers", "gold", "--path", "current"])
    assert got.output.strip() == "1"
    assert _head_message(repo).startswith("[BREAK-GLASS] ")


@pytest.mark.parametrize("command", [["ls", "helmvars"], ["push"]], ids=["ls", "push"])
def test_a_repo_that_cannot_be_cloned_fails_with_a_message(
    tmp_path: Path, monkeypatch, command: list[str]
):
    monkeypatch.setenv("DFE_ENGINE_GITOPS_REPO_URL", str(tmp_path / "nowhere.git"))
    reset_settings()

    result = _run(tmp_path / "clone", command)

    assert result.exit_code == 1, result.output
    assert result.output.startswith("Error: ")


def test_push_no_remote_is_noop(repo: Path):
    result = _run(repo, ["push"])
    assert result.exit_code == 0, result.output
    assert "no remote" in result.output.lower() or "nothing" in result.output.lower()


@pytest.fixture
def remote(repo: Path, tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    """A bare deploy repo holding the clone's seed commit, configured as the remote."""
    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir()
    bare = deploy_dir / "remote.git"
    porcelain.init(str(bare), bare=True)
    branch = porcelain.active_branch(str(repo)).decode()
    porcelain.push(str(repo), str(bare), f"refs/heads/{branch}".encode(), errstream=io.BytesIO())
    monkeypatch.setenv("DFE_ENGINE_GITOPS_REPO_URL", str(bare))
    monkeypatch.setenv("DFE_ENGINE_GITOPS_BRANCH", branch)
    reset_settings()
    return bare, branch


def _break_glass_set(repo: Path, value: str) -> None:
    result = _run(
        repo,
        ["set", "helmvars", "receiver-default", "keda.maxReplicas", value]
        + ["--reason", "rogue pod", "--yes", "--no-push"],
    )
    assert result.exit_code == 0, result.output


def _remote_head(bare: Path, branch: str) -> bytes:
    with Repo(str(bare)) as r:
        return r.refs[Ref(f"refs/heads/{branch}".encode())]


def test_push_lands_break_glass_commits_on_the_remote(repo: Path, remote: tuple[Path, str]):
    """The commit made with push off is pushed, not reset away as a lost push race."""
    bare, branch = remote
    _break_glass_set(repo, "0")
    with Repo(str(repo)) as r:
        break_glass = r.head()
    assert "unpushed commits: 1" in _run(repo, ["status"]).output

    result = _run(repo, ["push"])

    assert result.exit_code == 0, result.output
    assert "pushed to" in result.output
    assert _remote_head(bare, branch) == break_glass
    assert "unpushed commits: 0" in _run(repo, ["status"]).output
    got = _run(repo, ["get", "helmvars", "receiver-default", "--path", "keda.maxReplicas"])
    assert got.output.strip() == "0"


def test_push_refuses_a_moved_remote_and_keeps_the_commits(
    repo: Path, remote: tuple[Path, str], tmp_path: Path
):
    """Another writer moved the remote: nothing is pushed and the local commit stays."""
    bare, branch = remote
    _break_glass_set(repo, "0")
    with Repo(str(repo)) as r:
        break_glass = r.head()
    other = tmp_path / "other-clone"
    porcelain.clone(str(bare), str(other), branch=branch.encode(), errstream=io.BytesIO())
    (other / "elsewhere.yaml").write_text("x: 1\n")
    porcelain.add(str(other), paths=[str(other / "elsewhere.yaml")])
    porcelain.commit(str(other), message=b"another writer", author=b"t <t@t>", committer=b"t <t@t>")
    porcelain.push(str(other), str(bare), f"refs/heads/{branch}".encode(), errstream=io.BytesIO())
    moved = _remote_head(bare, branch)

    result = _run(repo, ["push"])

    assert result.exit_code != 0, result.output
    assert "Nothing was pushed" in result.output
    assert _remote_head(bare, branch) == moved
    with Repo(str(repo)) as r:
        assert r.head() == break_glass


@pytest.mark.parametrize("point", ["staged", "locked", "review"])
def test_a_write_puts_back_what_a_killed_daemon_left(repo: Path, point: str):
    with Repo(str(repo)) as r:
        seed = r.head()
    kill_a_write(repo, porcelain.active_branch(str(repo)).decode(), point)
    left = {path.name for path in repo.glob("governance/policies/*")}
    more = [f"values/more-{n}.yaml" for n in range(6)]
    with (repo / ".git" / "dfe-unfinished-write").open("a", encoding="utf-8") as marker:
        marker.writelines(f"\n{path}" for path in more)

    result = _run(
        repo,
        ["set", "helmvars", "receiver-default", "keda.maxReplicas", "0"]
        + ["--reason", "rogue pod", "--yes", "--no-push"],
    )

    assert result.exit_code == 0, result.output
    assert left == {"killed.yaml"}
    told = result.stderr.splitlines()
    heading = told.index("put back what a killed daemon left:")
    listed = [line for line in told[heading + 1 :] if line.startswith("  ")]
    locks = ["  .git/index.lock"] if point == "locked" else []
    assert listed == ["  governance/policies/killed.yaml", *(f"  {path}" for path in more), *locks]
    with Repo(str(repo)) as r:
        head = r[r.head()]
        assert isinstance(head, Commit)
        assert head.parents == [seed]
        before = r[seed]
        assert isinstance(before, Commit)
        changes = tree_changes(r.object_store, before.tree, head.tree)
        assert [c.new.path for c in changes if c.new] == [b"values/receiver-default.yaml"]


def test_push_leaves_out_what_a_killed_daemon_left(repo: Path, remote: tuple[Path, str]):
    bare, branch = remote
    _break_glass_set(repo, "0")
    with Repo(str(repo)) as r:
        break_glass = r.head()
    kill_a_write(repo, branch, "review")

    result = _run(repo, ["push"])

    assert result.exit_code == 0, result.output
    assert "governance/policies/killed.yaml" in result.stderr
    assert _remote_head(bare, branch) == break_glass


def test_a_write_keeps_a_commit_the_remote_holds(repo: Path, remote: tuple[Path, str]):
    bare, branch = remote
    kill_a_write(repo, branch, "landed", str(bare))
    landed = _remote_head(bare, branch)

    _break_glass_set(repo, "0")
    result = _run(repo, ["push"])

    assert result.exit_code == 0, result.output
    assert "pushed to" in result.output
    with Repo(str(bare)) as r:
        head = r[_remote_head(bare, branch)]
        assert isinstance(head, Commit)
        assert head.parents == [landed]


def test_push_after_a_kill_the_remote_took_has_nothing_to_push(
    repo: Path, remote: tuple[Path, str]
):
    bare, branch = remote
    kill_a_write(repo, branch, "landed", str(bare))
    landed = _remote_head(bare, branch)

    result = _run(repo, ["push"])

    assert result.exit_code == 0, result.output
    assert "nothing to push" in result.output
    assert "took commit" not in result.stderr
    assert _remote_head(bare, branch) == landed
    with Repo(str(repo)) as r:
        assert r.head() == landed


def test_a_write_names_the_commit_it_takes_off_when_the_remote_cannot_be_asked(
    repo: Path, remote: tuple[Path, str]
):
    bare, branch = remote
    kill_a_write(repo, branch, "landed", str(bare))
    landed = _remote_head(bare, branch).decode()
    bare.rename(bare.with_name("away.git"))

    result = _run(
        repo,
        ["set", "helmvars", "receiver-default", "keda.maxReplicas", "0"]
        + ["--reason", "rogue pod", "--yes", "--no-push"],
    )

    assert result.exit_code == 0, result.output
    told = f"took commit {landed} off {branch}, and the remote couldn't be asked"
    assert told in result.stderr


_VALUES = "values/receiver-default.yaml"


@pytest.mark.parametrize(
    ("edited", "staged"),
    [(_VALUES, False), (_VALUES, True), ("theirs.yaml", False)],
    ids=["edited", "staged", "untracked"],
)
def test_push_on_a_clone_behind_the_remote_keeps_hand_edits(
    repo: Path, remote: tuple[Path, str], edited: str, staged: bool
):
    bare, branch = remote
    with Repo(str(repo)) as r:
        seed = r.head()
    edit_branch(bare, branch, "theirs.yaml", "x: 1\n")
    by_hand = "by: hand\n"
    (repo / edited).write_text(by_hand, encoding="utf-8")
    if staged:
        porcelain.add(str(repo), paths=[str(repo / edited)])

    result = _run(repo, ["push"])

    assert result.exit_code == 1, result.output
    assert f"  {edited}" in result.stderr.splitlines()
    assert "Commit them or put them back" in result.stderr
    assert (repo / edited).read_text(encoding="utf-8") == by_hand
    with Repo(str(repo)) as r:
        assert r.head() == seed


def test_push_on_a_clone_only_behind_moves_it_on(repo: Path, remote: tuple[Path, str]):
    bare, branch = remote
    edit_branch(bare, branch, "theirs.yaml", "x: 1\n")
    (repo / "notes.txt").write_text("mine\n", encoding="utf-8")

    result = _run(repo, ["push"])

    assert result.exit_code == 0, result.output
    assert "nothing to push" in result.output
    assert (repo / "theirs.yaml").exists()
    assert (repo / "notes.txt").exists()


def test_a_read_leaves_what_a_write_in_progress_staged(repo: Path):
    kill_a_write(repo, porcelain.active_branch(str(repo)).decode(), "locked")

    result = _run(repo, ["ls", "helmvars"])

    assert result.exit_code == 0, result.output
    assert (repo / ".git" / "index.lock").is_file()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only directory")
def test_a_clone_that_cannot_be_put_right_takes_no_write(repo: Path):
    kill_a_write(repo, porcelain.active_branch(str(repo)).decode(), "staged")
    (repo / ".git").chmod(0o500)
    try:
        result = _run(
            repo,
            ["set", "helmvars", "receiver-default", "keda.maxReplicas", "0"]
            + ["--reason", "rogue pod", "--yes", "--no-push"],
        )
    finally:
        (repo / ".git").chmod(0o700)

    assert result.exit_code == 1, result.output
    assert "Error: this clone holds an unfinished write" in result.stderr
    assert _head_message(repo).startswith("seed:")


def _pack_count(repo: Path) -> int:
    with Repo(str(repo)) as r:
        return r.object_store.count_pack_files()


def test_a_write_consolidates_the_clones_packs_once_they_are_due(repo: Path, monkeypatch):
    """No daemon runs the background consolidation, so the write that commits does it."""
    monkeypatch.setenv("DFE_ENGINE_GITOPS_PACK_PACKS", "3")
    reset_settings()
    for i in range(4):
        extra = repo / f"extra-{i}.yaml"
        extra.write_text(f"n: {i}\n")
        porcelain.add(str(repo), paths=[str(extra)])
        porcelain.commit(
            str(repo), message=f"extra {i}".encode(), author=b"t <t@t>", committer=b"t <t@t>"
        )
        with Repo(str(repo)) as r:
            r.object_store.pack_loose_objects()
    assert _pack_count(repo) == 4

    _break_glass_set(repo, "0")

    assert _pack_count(repo) == 1
    assert "receiver-default" in _head_message(repo)


def test_ch_cloud_is_mounted():
    assert "ch-cloud" in [group.name for group in local_app.registered_groups]


# --- the one shared fetcher ---------------------------------------------------


def _fetchers_either_side_of_an_upgrade(path: Path) -> None:
    """Two crates_io and pypi fetchers: one overlay compiled now, one stored with the old org."""
    crud = GitCrud(GitopsRepo(local_path=str(path), push=False), default_registry())
    polls = {"crates-a": ("crates_io", "crates"), "pypi-b": ("pypi", "packages")}
    for name, (source_type, key) in polls.items():
        fetcher = {"source_type": source_type, "config": {key: ["dfe-fetcher"]}}
        doc = {"source": name, "state": "active", "fetcher": fetcher}
        crud.put("sources", name, doc, "seed", message="seed: source")
    sources = SourceRegistry(crud=crud)
    for name in polls:
        app = instances.instance_of("dfe-fetcher", name)
        overlay = instances.initial_overlay(app)
        compiled = routing.compile_for(
            app.descriptor, sources, get_settings(), instance=name, tenancy=Tenancy()
        )
        routing.apply(app.descriptor, overlay, compiled)
        if name == "pypi-b":
            overlay["config"]["org_id"] = overlay["config"]["default_org_id"] = "default"
        crud.put(instances.HELMVARS_CLASS, app.overlay_name, overlay, "seed", message="seed: app")


@pytest.fixture
def compose(monkeypatch, tmp_path_factory) -> Iterator[Path]:
    """A Compose deployment that renders its apps' config, and its config directory."""
    out = tmp_path_factory.mktemp("compose")
    monkeypatch.setenv("DFE_ENGINE_DEPLOYMENT_TARGET", "docker")
    monkeypatch.setenv("DFE_ENGINE_DEPLOYMENT_APP_CONFIG_DIR", str(out / "app-config"))
    monkeypatch.setenv("DFE_CONFIG_DIR", str(out / "config"))
    reset_settings()
    # An earlier command in this process leaves the write check set, and seeding is not judged.
    appconfig.judge_writes_by(None)
    yield out / "config"
    appconfig.judge_writes_by(None)
    read_tenancy_from(None)


@pytest.mark.parametrize(("orgs", "refused"), [("absent", False), ("damaged", True)])
def test_set_counts_orgs_it_cannot_read_as_holding_a_relay(
    repo: Path, compose: Path, orgs: str, refused: bool
):
    if orgs == "damaged":
        (compose / "orgs").mkdir(parents=True)
        (compose / "orgs" / "acme.yaml").write_text("name: [\n", encoding="utf-8")
    name = instances.instance_of("dfe-loader", "main").overlay_name
    (repo / "values" / f"{name}.yaml").write_text("replicaCount: 1\n", encoding="utf-8")
    porcelain.add(str(repo), paths=[str(repo / "values" / f"{name}.yaml")])
    porcelain.commit(str(repo), message=b"seed: loader", author=b"seed <seed@example.com>")

    def put(path: str, value: str):
        args = ["set", "helmvars", name, path, value, "--reason", "r", "--yes", "--no-push"]
        return _run(repo, args)

    healthy = put("replicaCount", "3")
    faulty = put("config.routing.dlq.enabled", "false")

    assert healthy.exit_code == 0, healthy.output
    assert (faulty.exit_code != 0) is refused, faulty.output
    assert ("routing.dlq.enabled" in f"{faulty.output}{faulty.exception}") is refused


@pytest.mark.parametrize(
    ("orgs", "path", "value", "taken"),
    [
        # The other overlay is compiled as the engine would write it now.
        ("readable", "resources.limits.memory", "1Gi", True),
        ("readable", "config.org_id", "acme", False),
        # With no orgs, or damaged ones, the overlays are compared as stored.
        ("absent", "resources.limits.memory", "1Gi", False),
        ("damaged", "resources.limits.memory", "1Gi", False),
    ],
)
def test_set_judges_the_shared_fetcher_with_the_orgs_where_it_can_read_them(
    repo: Path, compose: Path, orgs: str, path: str, value: str, taken: bool
):
    if orgs != "absent":
        (compose / "orgs").mkdir(parents=True)
    if orgs == "damaged":
        (compose / "orgs" / "acme.yaml").write_text("name: [\n", encoding="utf-8")
    _fetchers_either_side_of_an_upgrade(repo)
    overlay = instances.instance_of("dfe-fetcher", "crates-a").overlay_name
    write = ["set", "helmvars", overlay, path, value, "--reason", "r", "--yes", "--no-push"]

    result = _run(repo, write)

    assert (result.exit_code == 0) is taken, result.output
    if not taken:
        assert "cannot share the one dfe-fetcher" in f"{result.output}{result.exception}"


def test_orgs_the_operator_may_only_read_stop_no_command(repo: Path, compose: Path):
    orgs = compose / "orgs"
    orgs.mkdir(parents=True)
    orgs.chmod(0o500)
    try:
        result = _run(repo, ["ls", "helmvars"])
    finally:
        orgs.chmod(0o700)

    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "receiver-default" in result.output
