#  Project:      dfe-engine
#  File:         tests/support/feed_pass_lab.py
#  Purpose:      A deploy repo with one feed, and what a pass over it runs on
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pass over a real deploy repo, with a counter that is told what to say."""

from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.feeds.lease import Held
from dfe_engine.feeds.rule_pass import PassDeps, RulePass, Sources
from dfe_engine.feeds.trial import Trials
from dfe_engine.feeds.types import FeedType, SourceView
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitops.repo import GitopsRepo
from tests.support.deploy_remote import seeded_remote
from tests.support.feed_types import NAME, MadeUpType
from tests.support.feed_world import Counter, item


class Lab:
    """A deploy repo holding one feed, one item and one group, and what a pass runs on."""

    def __init__(self, tmp_path: Path) -> None:
        if (tmp_path / "remote.git").exists():
            # Another process made it, so this one takes it up as a restarted engine does.
            self.remote = tmp_path / "remote.git"
            with Repo(str(self.remote)) as bare:
                branch = bare.refs.follow(Ref(b"HEAD"))[0][-1].decode().removeprefix("refs/heads/")
        else:
            self.remote, branch = seeded_remote(tmp_path)
        repo = GitopsRepo(
            local_path=str(tmp_path / "deploy"),
            repo_url=str(self.remote),
            branch=branch,
            push=True,
        )
        repo.ensure()
        self.crud = GitCrud(repo, default_registry())
        self.counter = Counter()
        self.trials: Trials = self.counter
        self.types: dict[str, FeedType] = {NAME: MadeUpType()}
        self.posture = WritePosture(environment="dev", mode="solo")
        self.held: Held | None = Held()
        self.orgs = {"acme": ("acme",), "beta": ("beta",)}
        self.followed: list[list[str]] = []
        self.sources_read = 0
        self.today = date(2026, 12, 9)
        self.unbuilt: dict[str, str] = {}
        self.left_out: dict[str, str] = {}
        self.columns = {"a"}
        self.column_types: dict[str, str] = {}
        self.definition: dict[str, Any] = {}
        self.database = "db"
        # One table for every source, where set.
        self.table: str | None = None
        self.read_wait: float = 60
        self.count_wait: float = 60
        self.names = ["wef"]
        self.pass_ = RulePass(self.deps)

    def seed(self) -> None:
        self.put("feeds", "core", {"type": NAME, "from": "git", "location": "https://x/r.git"})
        self.put("catalogue", "core/one", item().to_doc())
        self.put("rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["acme", "beta"]})

    @contextmanager
    def lease(self, name: str) -> Generator[Held | None]:
        yield self.held

    def sources(self) -> Sources:
        self.sources_read += 1
        views = {
            name: SourceView(
                name,
                self.database,
                self.table or name,
                frozenset(self.columns),
                dict(self.definition),
                dict(self.column_types),
            )
            for name in self.names
        }
        return Sources(views, self.unbuilt, self.left_out)

    def deps(self) -> PassDeps:
        return PassDeps(
            crud=self.crud,
            posture=self.posture,
            types=self.types,
            trials=self.trials,
            sources=self.sources,
            orgs=lambda: dict(self.orgs),
            follow=self.followed.append,
            lease=self.lease,
            cron="*/15 * * * *",
            today=lambda: self.today,
            read_wait_seconds=self.read_wait,
            count_wait_seconds=self.count_wait,
        )

    def put(self, cls: str, name: str, doc: dict[str, Any]) -> None:
        self.crud.put_many([(cls, name, doc)], "test", f"cfg: {name}")

    def write_file(self, rel: str, text: str) -> None:
        self.crud.repo.publish({rel: text}, "cfg: by hand")

    def messages(self) -> list[str]:
        with Repo(str(self.crud.repo.path)) as repo:
            return [entry.commit.message.decode() for entry in repo.get_walker()]

    def held_orgs(self) -> list[str]:
        [entry] = self.crud.get("hunts", "feeds_wef")["rules"]
        return sorted(entry.get("held", {}))
