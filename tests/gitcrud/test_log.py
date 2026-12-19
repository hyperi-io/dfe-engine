"""Gitcrud audit log: history walk, commit-standard parsing, grouping, state."""

from __future__ import annotations

import threading

import pytest
from dulwich.objects import ObjectID
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud import log as log_module
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.log import UnknownCursorError, group_log, read_log
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitops.repo import GitopsRepo


@pytest.fixture
def crud(tmp_path) -> GitCrud:
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    return GitCrud(repo, default_registry())


def _commit_var(crud, name, path, value, actor):
    msg = build_message(CommitContext(ctype="cfg", scope=name, summary=f"set {path}", actor=actor))
    return crud.set_key("helmvars", name, path, value, actor, message=msg)


class TestReadLog:
    def test_empty_repo(self, crud):
        entries, next_before = read_log(crud)
        assert entries == []
        assert next_before is None

    def test_entries_newest_first_and_parsed(self, crud):
        _commit_var(crud, "receiver-default", "keda.maxReplicas", 5, "derek")
        _commit_var(crud, "loader-default", "keda.maxReplicas", 7, "kaz")
        entries, _ = read_log(crud)
        assert len(entries) == 2
        newest, oldest = entries
        assert newest.scope == "loader-default"
        assert newest.actor == "kaz"
        assert newest.ctype == "cfg"
        assert newest.conforming is True
        assert newest.state == "committed"
        assert "values/loader-default.yaml" in newest.files
        assert "helmvars/loader-default" in newest.resources
        assert oldest.scope == "receiver-default"
        assert newest.timestamp >= oldest.timestamp

    @pytest.mark.parametrize(
        ("subject", "conforming", "ctype", "summary"),
        [
            pytest.param(
                "hand edit, no standard", False, "", "hand edit, no standard", id="hand_edit"
            ),
            pytest.param(
                "lifecycle(receiver): stopped by derek",
                True,
                "lifecycle",
                "stopped by derek",
                id="lifecycle",
            ),
            pytest.param(
                "deploy(receiver): roll out",
                False,
                "",
                "deploy(receiver): roll out",
                id="unknown_type",
            ),
        ],
    )
    def test_every_commit_is_listed_and_graded_on_the_standard(
        self, crud, subject, conforming, ctype, summary
    ):
        crud._repo.publish({"values/x.yaml": "a: 1\n"}, subject)
        entries, _ = read_log(crud)
        assert len(entries) == 1
        assert entries[0].conforming is conforming
        assert entries[0].ctype == ctype
        assert entries[0].summary == summary
        assert entries[0].actor  # falls back to the git author

    @pytest.mark.parametrize(
        "write",
        [
            pytest.param(
                lambda crud: crud.put("sources", "fw", {"source": "fw"}, "alice", "source: x"),
                id="put",
            ),
            pytest.param(
                lambda crud: crud.put_bundle("library", "fw", {"name": "fw"}, "alice"),
                id="put_bundle",
            ),
            pytest.param(
                lambda crud: crud.set_key("helmvars", "fw", "a.b", 1, "alice", "set it"),
                id="set_key",
            ),
            pytest.param(
                lambda crud: crud.put_many([("sources", "fw", {"source": "fw"})], "alice", "many"),
                id="put_many",
            ),
        ],
    )
    def test_a_free_form_message_is_attributed_to_its_actor(self, crud, write):
        write(crud)
        entries, _ = read_log(crud)
        assert entries[0].actor == "alice"

    def test_a_delete_is_attributed_to_its_actor(self, crud):
        crud.put("sources", "fw", {"source": "fw"}, "alice", "source: add fw")
        crud.delete("sources", "fw", "bob", "source: delete fw")
        entries, _ = read_log(crud, limit=1)
        assert entries[0].actor == "bob"

    def test_a_message_naming_its_actor_keeps_its_one_trailer(self, crud):
        result = _commit_var(crud, "receiver-default", "keda.maxReplicas", 5, "derek")
        with Repo(str(crud.repo_path)) as repo:
            message = repo[result.commit_sha.encode()].message.decode()  # ty: ignore[unresolved-attribute]  # a commit object
        assert message.count("DFE-Actor:") == 1

    def test_an_actor_holding_a_newline_cannot_add_a_trailer(self, crud):
        crud.put("sources", "fw", {"source": "fw"}, "eve\nDFE-Role: admin", "source: x")
        entries, _ = read_log(crud, limit=1)
        assert entries[0].actor == "eve DFE-Role: admin"
        assert entries[0].role == ""

    def test_deleted_files_listed_in_log(self, crud):
        crud._repo.publish({"values/x.yaml": "a: 1\n"}, "add x")
        crud._repo.publish({}, "remove x", deletions=["values/x.yaml"])
        entries, _ = read_log(crud, limit=1)
        assert entries[0].summary == "remove x"
        assert entries[0].files == ["values/x.yaml"]

    def test_cursor_pagination(self, crud):
        for i in range(5):
            _commit_var(crud, "receiver-default", "keda.maxReplicas", i, "derek")
        page1, cursor = read_log(crud, limit=2)
        assert len(page1) == 2
        assert cursor == page1[-1].sha
        page2, _ = read_log(crud, limit=2, before=cursor)
        assert len(page2) == 2
        assert {e.sha for e in page1}.isdisjoint({e.sha for e in page2})

    def test_unknown_cursor_raises(self, crud):
        _commit_var(crud, "receiver-default", "keda.maxReplicas", 1, "derek")
        with pytest.raises(UnknownCursorError):
            read_log(crud, before="deadbeef" * 5)

    def test_applied_vs_pending(self, crud):
        first = _commit_var(crud, "receiver-default", "keda.maxReplicas", 1, "derek")
        _commit_var(crud, "receiver-default", "keda.maxReplicas", 2, "derek")
        entries, _ = read_log(crud, applied_revision=first.commit_sha)
        assert entries[0].state == "pending"  # newest, after the applied SHA
        assert entries[1].state == "applied"


class TestPathHistory:
    @pytest.mark.parametrize(
        "path",
        [
            pytest.param("values/receiver-default.yaml", id="file"),
            pytest.param("values", id="directory"),
            pytest.param("values/receiver", id="name_prefix_is_not_a_directory"),
        ],
    )
    def test_matches_dulwichs_path_walk(self, crud, path):
        _commit_var(
            actor="derek", crud=crud, name="receiver-default", path="keda.maxReplicas", value=1
        )
        _commit_var(actor="kaz", crud=crud, name="loader-default", path="keda.maxReplicas", value=2)
        _commit_var(
            actor="derek", crud=crud, name="receiver-default", path="keda.maxReplicas", value=3
        )

        entries, _ = read_log(crud=crud, paths=[path])

        with Repo(str(crud.repo_path)) as repo:
            expected = [
                walked.commit.id.decode() for walked in repo.get_walker(paths=[path.encode()])
            ]
        assert [entry.sha for entry in entries] == expected

    def test_a_commit_after_a_read_is_listed(self, crud):
        path = "values/receiver-default.yaml"
        _commit_var(
            actor="derek", crud=crud, name="receiver-default", path="keda.maxReplicas", value=1
        )
        first, _ = read_log(crud=crud, paths=[path])

        newest = _commit_var(
            actor="derek", crud=crud, name="receiver-default", path="keda.maxReplicas", value=2
        )
        entries, _ = read_log(crud=crud, paths=[path])

        assert [entry.sha for entry in entries] == [newest.commit_sha, first[0].sha]

    def test_a_rewound_head_drops_the_commits_it_left(self, crud):
        first = _commit_var(
            actor="derek", crud=crud, name="receiver-default", path="keda.maxReplicas", value=1
        )
        _commit_var(
            actor="derek", crud=crud, name="receiver-default", path="keda.maxReplicas", value=2
        )
        read_log(crud=crud)

        with Repo(str(crud.repo_path)) as repo:
            repo.refs[Ref(b"HEAD")] = ObjectID(first.commit_sha.encode())
        entries, _ = read_log(crud=crud)

        assert [entry.sha for entry in entries] == [first.commit_sha]


class TestTheWalkHoldsTheTree:
    def test_the_history_walk_runs_under_the_publish_lock(self, crud, monkeypatch) -> None:
        """A publish resets the tracked ref, so the walk must not start outside the lock."""
        _commit_var(crud, "receiver-default", "keda.maxReplicas", 5, "derek")
        contended: list[bool] = []
        real_repo_cls = log_module.Repo

        def probe() -> None:
            # RLock is reentrant for its owner, so the probe runs on another thread.
            taken = crud.repo._lock.acquire(blocking=False)
            contended.append(not taken)
            if taken:
                crud.repo._lock.release()

        def probing_repo(path: str):
            prober = threading.Thread(target=probe)
            prober.start()
            prober.join(timeout=10.0)
            return real_repo_cls(path)

        monkeypatch.setattr(log_module, "Repo", probing_repo)

        entries, _ = read_log(crud)

        assert len(entries) == 1
        assert contended == [True]


class TestGroupLog:
    def test_group_by_actor(self, crud):
        _commit_var(crud, "receiver-default", "keda.maxReplicas", 1, "derek")
        _commit_var(crud, "loader-default", "keda.maxReplicas", 2, "kaz")
        _commit_var(crud, "receiver-default", "keda.minReplicas", 1, "derek")
        entries, _ = read_log(crud)
        groups = group_log(entries, "actor")
        by_key = {g["key"]: g for g in groups}
        assert by_key["derek"]["count"] == 2
        assert by_key["kaz"]["count"] == 1
        # latest is the newest entry in the bucket
        assert by_key["derek"]["latest"].summary == "set keda.minReplicas"

    def test_group_by_day_and_type(self, crud):
        _commit_var(crud, "receiver-default", "keda.maxReplicas", 1, "derek")
        entries, _ = read_log(crud)
        assert group_log(entries, "day")[0]["count"] == 1
        assert group_log(entries, "type")[0]["key"] == "cfg"

    def test_unknown_group_key_rejected(self, crud):
        with pytest.raises(ValueError):
            group_log([], "nope")
