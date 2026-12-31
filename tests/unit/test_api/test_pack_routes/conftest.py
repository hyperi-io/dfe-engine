#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/conftest.py
#  Purpose:      The API over a deploy repo, with packs a test can change
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pack routes over a real deploy repo that pushes to a real git remote.

There is no ClickHouse here, so no source's table is ever created.
"""

import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import dfe_schemas
import pytest
from dulwich.repo import Repo
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.api.v1 import sources as sources_module
from dfe_engine.api.v1.packs import converge_main, shipped_packs_directory
from dfe_engine.api.v1.sources import MergedDeploysPass
from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.settings import GitopsSettings
from dfe_engine.source.deployment import SourceDeploymentStore
from dfe_engine.source.models import landing_topic
from dfe_engine.yaml_utils import yaml_dump, yaml_load
from tests.support.deploy_remote import merge_branch, remote_files, seeded_remote
from tests.unit.test_hyperdx.fake_hyperdx import FakeHyperDX

FIXTURES = Path(__file__).parents[3] / "fixtures" / "packs"
TELCO = "demo-telco"
BAKERY = "bakery"
# What each pack is installed with where a test doesn't care.
SETTINGS: dict[str, dict[str, Any]] = {
    TELCO: {"bgp_org": "org_a"},
    BAKERY: {"min_celsius": 180},
}
PACK_FILES = ("packs/", "config/sources/", "config/rules/", "config/hunts/")


@pytest.fixture
def api_settings(api_settings, tmp_path):
    """The API tests' settings, with a deploy repo and the schemas the packs pin."""
    remote, branch = seeded_remote(tmp_path)
    api_settings.gitops = GitopsSettings(
        enabled=True,
        mode="solo",
        branch=branch,
        local_path=str(tmp_path / "deploy"),
        push=True,
        repo_url=str(remote),
        # A test runs a pass itself, so the timer never does after the one at start.
        converge_interval_seconds=3600,
    )
    shipped = Path(dfe_schemas.__file__).parent / "data"
    pinned = ("meta/syslog.yaml", "common-header/timeseries.yaml", "meta/elastic/ecs.yaml")
    endpoints = [
        str(path.relative_to(shipped))
        for part in ("derived", "additional")
        for path in (shipped / part / "endpoint").rglob("*.yaml")
    ]
    for schema in (*pinned, *endpoints):
        target = Path(api_settings.schemas.schemas_dir) / schema
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(shipped / schema, target)
    return api_settings


@pytest.fixture(autouse=True)
def no_clickhouse(api_settings, customer_orgs, refusing_clickhouse) -> None:
    """Two customer orgs, and a ClickHouse that refuses every connection, given up on at once."""
    api_settings.clickhouse.resilience.budget_seconds = 0.1
    api_settings.clickhouse.interactive_budget_seconds = 0.1


class RecordingForge:
    """Opens each review PR as a forge would, recording it."""

    def __init__(self) -> None:
        self.titles: list[str] = []

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.titles.append(title)
        return PullRequest(number=1, url="http://forge/pr/1", branch=head)

    def find_open_pull_request(self, *, head, base) -> PullRequest:
        return PullRequest(number=1, url="http://forge/pr/1", branch=head)


@dataclass
class Bench:
    """The API with a directory of packs a test can change, as another engine release would."""

    client: TestClient
    app: Any
    headers: dict[str, str]
    packs: Path
    remote: Path

    @property
    def crud(self) -> GitCrud:
        return self.app.state.gitcrud

    def act(self, pack: str, change: str, body: dict | None = None, **query: Any):
        """Send a change, with no body at all where *body* is None."""
        return self.client.post(
            f"/api/v1/packs/{pack}/{change}", json=body, params=query, headers=self.headers
        )

    def install(self, pack: str, **changes: Any) -> dict:
        body = {"orgs": ["org_a"], "parameters": SETTINGS.get(pack, {}), **changes}
        return self.ok(self.act(pack, "install", body))

    def get(self, pack: str) -> dict:
        return self.ok(self.client.get(f"/api/v1/packs/{pack}", headers=self.headers))

    def states(self, pack: str) -> dict[str, str]:
        """What became of each object of an installed pack."""
        return {f"{o['kind']}/{o['name']}": o["state"] for o in self.get(pack)["objects"]}

    @staticmethod
    def ok(response) -> dict:
        assert response.status_code == 200, response.text
        return response.json()

    def files(self, *directories: str) -> set[str]:
        """The deploy repo's files under *directories*, on the remote."""
        return remote_files(self.remote, directories or PACK_FILES)

    def review_files(self, branch: str) -> set[str]:
        """The deploy repo's files on a review branch, as :meth:`files` gives main's."""
        return remote_files(self.remote, PACK_FILES, branch=branch)

    def hold(self) -> RecordingForge:
        """Hold every write from here on for review, and return the forge that opens each one."""
        self.app.state.settings.env = "production"
        self.app.state.settings.gitops.mode = "team"
        self.app.state.forge = RecordingForge()
        _registries["source"]._posture = WritePosture.from_settings(
            self.app.state.settings, forge=self.app.state.forge
        )
        return self.app.state.forge

    def merge(self, branch: str) -> None:
        """Merge a review as a forge does, with a merge commit on main."""
        merge_branch(self.remote, branch)

    @property
    def store(self) -> SourceDeploymentStore:
        """What this engine has deployed."""
        return SourceDeploymentStore.from_settings(self.app.state.settings)

    def commits(self) -> list[str]:
        """The subject of every commit on the remote, newest first."""
        with Repo(str(self.remote)) as repo:
            walker = repo.get_walker(include=[repo.head()])
            return [entry.commit.message.decode().splitlines()[0] for entry in walker]

    def ship(self, pack: str, version: str, change: Callable[[Path], None] | None = None) -> None:
        """Replace the shipped pack with a later version of it."""
        edit(self.packs / pack / "pack.yaml", version=version)
        if change is not None:
            change(self.packs / pack)

    def settle(self) -> MergedDeploysPass:
        """Run the engine's pass over main."""
        portal = self.client.portal
        assert portal is not None
        return portal.call(converge_main, self.app)


def damage(bench: Bench, path: str, text: str = "a: [") -> None:
    """Commit *text* over a file of the deploy repo, as a hand edit does."""
    bench.crud.repo.publish({path: text}, "hand edit")


def edit(path: Path, **changes: Any) -> None:
    """Change top-level keys of a YAML file."""
    yaml_dump({**yaml_load(path), **changes}, path)


def actions(change: dict) -> dict[str, str]:
    """What a change does to each object."""
    return {f"{o['kind']}/{o['name']}": o["action"] for o in change["objects"]}


def manifest(**changes: Any) -> Callable[[Bench], None]:
    """A change of the bakery's manifest."""
    return lambda bench: edit(bench.packs / BAKERY / "pack.yaml", **changes)


def content(relative: str, **changes: Any) -> Callable[[Bench], None]:
    """A change of one of the bakery's content files."""
    return lambda bench: edit(bench.packs / BAKERY / relative, **changes)


@pytest.fixture
def running_bench(client, app, admin_headers, tmp_path, monkeypatch) -> Bench:
    """The API over the fixture packs, with the engine's own passes running and no table in ClickHouse."""
    monkeypatch.setattr(sources_module, "ch_admin_client", lambda _settings: None)
    monkeypatch.setattr(sources_module, "table_exists", lambda *_args: False)
    packs = tmp_path / "shipped"
    shutil.copytree(FIXTURES, packs)
    app.dependency_overrides[shipped_packs_directory] = lambda: packs
    return Bench(client, app, admin_headers, packs, tmp_path / "remote.git")


@pytest.fixture
def bench(running_bench: Bench) -> Bench:
    """The API with the engine's own passes stopped, so a test runs each one."""
    assert running_bench.app.state.merged_deploy_converge.close(30)
    return running_bench


@pytest.fixture
def forge(bench: Bench) -> RecordingForge:
    """A deployment that holds every write for review, and the forge that opens each one."""
    return bench.hold()


@pytest.fixture
def console(bench: Bench) -> FakeHyperDX:
    """A console the engine pushes each pack's dashboards to."""
    bench.app.state.hyperdx_client = FakeHyperDX()
    return bench.app.state.hyperdx_client


@dataclass
class Backends:
    """What the passes did to ClickHouse and Kafka, and what each of those refuses.

    Attributes:
        deployed: Each ``source@version`` whose table was made, in order.
        removed: Each topic taken down.
        refused: Sources whose tables ClickHouse refuses.
        meanwhile: Runs as each table is made, before the deploy reads the source it records.
    """

    deployed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    refused: set[str] = field(default_factory=set)
    meanwhile: Callable[[str], None] | None = None


@pytest.fixture
def backends(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> Backends:
    """Stand in for ClickHouse and Kafka, leaving the records and the commits real."""
    did = Backends()

    real = sources_module._apply_source_schema

    def apply(name, registry, settings, version, dry_run):
        if dry_run:
            return real(name, registry, settings, version, dry_run)
        if name in did.refused:
            raise RuntimeError(f"no table for {name}")
        did.deployed.append(f"{name}@{version}")
        if did.meanwhile is not None:
            did.meanwhile(name)
        source = registry.get_source(name)
        columns = [SimpleNamespace(name="_timestamp")]
        ddl = SimpleNamespace(columns=columns, create_table_ddl="CREATE TABLE t")
        return sources_module._AppliedSchema(source, version, ddl, {}, 1, "dfe", None)

    def ensure(source, *_args):
        return sources_module._SourceTopics([landing_topic(source.source)], [], [], [])

    def remove(name, topics, _settings):
        did.removed += topics
        return topics, []

    async def nothing(**_kwargs) -> None:
        return None

    monkeypatch.setattr(sources_module, "_apply_source_schema", apply)
    monkeypatch.setattr(sources_module, "_ensure_source_topics", ensure)
    monkeypatch.setattr(sources_module, "_remove_topics_named", remove)
    monkeypatch.setattr(sources_module, "_rebuild_all_sources", nothing)
    monkeypatch.setattr(sources_module, "_register_hyperdx_all_sources", nothing)
    return did
