#  Project:      dfe-engine
#  File:         tests/unit/test_orgs/test_seed.py
#  Purpose:      Tests for seeding organisations from settings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import socket
import time
from collections.abc import Iterator

import pytest

from dfe_engine.auth.api_keys import APIKeyStore
from dfe_engine.auth.groups import GroupStore
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.orgs import seed as seed_module
from dfe_engine.orgs.bound_records import OrgStores
from dfe_engine.orgs.credential_lock import CredentialLockError
from dfe_engine.orgs.registry import OrgExistsError, OrgRegistry, UnreadableOrgError
from dfe_engine.orgs.role_groups import ensure_org_role_groups
from dfe_engine.orgs.seed import seed_orgs
from dfe_engine.settings import SeedOrg
from dfe_engine.state_machines.setup import SETUP_MACHINE, STEP_ORGANISATIONS, SetupContext


@pytest.fixture
def registry(tmp_path):
    return OrgRegistry(tmp_path / "orgs")


@pytest.fixture
def keys(tmp_path):
    return APIKeyStore(tmp_path / "api-keys")


@pytest.fixture
def groups(tmp_path):
    return GroupStore(tmp_path / "groups")


@pytest.mark.parametrize(
    "refusal",
    [
        OrgExistsError("made by another engine"),
        CredentialLockError("held elsewhere"),
        SavedObjectsLeftError("a deleted org"),
        UnreadableOrgError(["initech"]),
    ],
    ids=[
        "made since the look",
        "the lock is held",
        "a mark can't be read",
        "an org file stopped loading",
    ],
)
def test_one_seed_refused_at_the_write_leaves_the_rest(
    groups, keys, registry, monkeypatch, refusal
):
    real = registry.create

    def create(name: str, **kwargs):
        if name == "acme":
            raise refusal
        return real(name, **kwargs)

    monkeypatch.setattr(registry, "create", create)

    created = seed_orgs(
        stores=OrgStores(groups=groups, keys=keys),
        registry=registry,
        seeds=[SeedOrg(name="acme"), SeedOrg(name="globex")],
    )

    assert created == ["globex"]


class TestSeedOrgs:
    def test_a_seed_keeps_what_is_stored_under_its_name(self, groups, keys, registry, monkeypatch):
        ensure_org_role_groups(group_store=groups, org="acme")
        groups.add_member("acme-admins", "kim")
        keys.create("live", groups=["acme-admins"])
        warned: list[dict] = []
        monkeypatch.setattr(
            seed_module.logger, "warning", lambda _message, **fields: warned.append(fields)
        )

        created = seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=[SeedOrg(name="acme")],
        )

        assert created == ["acme"]
        assert groups.get("acme-admins").members == ["kim"]
        assert keys.get("live") is not None
        assert warned == [
            {
                "org": "acme",
                "members": 1,
                "accounts": 0,
                "api_keys": 1,
                "providers": 0,
                "ingest_credentials": 0,
            }
        ]

    def test_a_seed_writes_the_org_beside_a_group_file_that_does_not_load(
        self, groups, keys, registry, tmp_path
    ):
        damaged = tmp_path / "groups" / "acme-admins.yaml"
        damaged.write_text("members: [", encoding="utf-8")

        created = seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=[SeedOrg(name="acme")],
        )

        assert created == ["acme"]
        assert damaged.read_text(encoding="utf-8") == "members: ["

    def test_only_a_seed_a_damaged_org_file_may_name_is_skipped(
        self, groups, keys, registry, tmp_path
    ):
        registry.create(name="beta", org_ids=["beta", "gamma-eu"])
        file = tmp_path / "orgs" / "beta.yaml"
        file.write_text(f"bad: [line\n{file.read_text(encoding='utf-8')}", encoding="utf-8")

        created = seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=[SeedOrg(name="beta"), SeedOrg(name="gamma-eu"), SeedOrg(name="gamma")],
        )

        assert created == ["gamma"]

    def test_a_seed_differing_only_in_case_from_a_stored_org_is_skipped(
        self, groups, keys, registry
    ):
        seeds = [SeedOrg(name="Acme"), SeedOrg(name="acme", org_ids=["other"])]

        created = seed_orgs(
            stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds
        )

        assert (created, registry.get("acme")) == (["Acme"], None)

    def test_creates_absent_org_with_its_fields(self, groups, keys, registry):
        seeds = [SeedOrg(display_name="Acme Corp", name="acme", org_ids=["acme", "acme-sub"])]

        created = seed_orgs(
            stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds
        )

        assert created == ["acme"]
        org = registry.get("acme")
        assert org is not None
        assert org.display_name == "Acme Corp"
        assert org.org_ids == ["acme", "acme-sub"]

    def test_leaves_existing_org_untouched(self, groups, keys, registry):
        registry.create(display_name="Edited in console", name="acme", org_ids=["edited"])
        seeds = [SeedOrg(display_name="From config", name="acme", org_ids=["acme"])]

        created = seed_orgs(
            stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds
        )

        assert created == []
        org = registry.get("acme")
        assert org is not None
        assert org.display_name == "Edited in console"
        assert org.org_ids == ["edited"]

    def test_second_run_creates_nothing(self, groups, keys, registry):
        seeds = [SeedOrg(name="acme"), SeedOrg(name="globex")]

        assert seed_orgs(
            stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds
        ) == [
            "acme",
            "globex",
        ]
        assert (
            seed_orgs(stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds)
            == []
        )
        assert [org.name for org in registry.list()] == ["acme", "globex"]

    def test_never_deletes_an_org_the_seed_does_not_name(self, groups, keys, registry):
        registry.create(name="made-in-console")

        seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=[SeedOrg(name="acme")],
        )

        assert [org.name for org in registry.list()] == ["acme", "made-in-console"]

    def test_empty_seed_list_creates_nothing(self, groups, keys, registry):
        assert (
            seed_orgs(stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=[]) == []
        )
        assert registry.list() == []

    def test_a_seeded_org_alone_leaves_the_organisations_step_pending(self, groups, keys, registry):
        # The step asks which org is yours, which seeding an org does not answer.
        seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=[SeedOrg(name="acme")],
        )

        state = SETUP_MACHINE.evaluate(SetupContext(org_registry=registry))

        assert STEP_ORGANISATIONS in state.pending_steps


def _hunts(tmp_path, stored: dict):
    from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry

    hunts = HuntConfigRegistry(
        hunts_directory=tmp_path / "hunts", writable=True, refresh_interval=0
    )
    hunts.save(
        "windows_hunt",
        {"cron": "*/5 * * * *", "customers": sorted(stored), "customer_tenant_ids": stored},
    )
    return hunts


_IDS = "customer_tenant_ids"
_HUNT = {"cron": "*/5 * * * *", "rules": ["certutil"]}


def _under_review(tmp_path):
    """A hunt registry on a local deploy repo whose every hunt write waits on review."""
    from dfe_engine.gitcrud import GitCrud, default_registry
    from dfe_engine.gitops.repo import GitopsRepo
    from dfe_engine.hunts.deploy_repo import DeployRepoStore
    from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry

    crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False), default_registry())
    crud.put("hunts", "seed", {**_HUNT, "customers": ["globex"]}, "seed")
    store = DeployRepoStore(crud, "hunts", environment="production", mode="team")
    return HuntConfigRegistry(deploy_repo=store)


class TestASeedBesideTheHunts:
    """The seed creates absent orgs and rewrites no hunt."""

    def test_a_hunt_naming_a_seeded_org_stays_refused_until_it_is_edited(
        self, groups, keys, registry, tmp_path
    ):
        """A deleted org's hunt holds no ids for it, and the seed adds none, so it reads nothing."""
        from dfe_engine.hunts.spec_loader import load_specs

        _hunts(tmp_path, {"acme": []})

        assert seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=[SeedOrg(name="acme")],
        ) == ["acme"]

        spec = load_specs(tmp_path / "hunts")["windows_hunt"]
        assert spec.unresolved_customers == ["acme"]

    def test_a_seed_a_hunt_still_reads_for_another_org_is_not_created(
        self, groups, keys, registry, tmp_path
    ):
        hunts = _hunts(tmp_path, {"gone": ["t1"]})
        seeds = [SeedOrg(name="newcorp", org_ids=["t1"]), SeedOrg(name="globex")]

        assert seed_orgs(
            stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds, hunts=hunts
        ) == ["globex"]

        assert registry.get("newcorp") is None

    def test_a_seed_a_pending_review_gives_another_org_is_not_created(
        self, groups, keys, registry, tmp_path
    ):
        """In production+team the hunt waits on a review branch, and merging it would read t1."""
        hunts = _under_review(tmp_path)
        hunts.save("windows_hunt", {**_HUNT, "customers": ["gone"], _IDS: {"gone": ["t1"]}})
        seeds = [SeedOrg(name="newcorp", org_ids=["t1"]), SeedOrg(name="globex")]

        assert seed_orgs(
            stores=OrgStores(groups=groups, keys=keys), registry=registry, seeds=seeds, hunts=hunts
        ) == ["globex"]

        assert registry.get("newcorp") is None

    def test_a_seed_the_forge_cannot_check_waits_for_the_next_boot(
        self, groups, keys, registry, tmp_path, monkeypatch
    ):
        from dfe_engine.gitops.repo import GitopsUnavailableError
        from dfe_engine.orgs import seed as seed_module

        warnings: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            seed_module.logger,
            "warning",
            lambda message, **fields: warnings.append((message, fields)),
        )
        answers: list[Exception | list] = [GitopsUnavailableError("forge down"), []]

        class _Hunts:
            def tenant_id_holders(self, *_args, **_kwargs) -> list:
                answer = answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer

        seeds = [SeedOrg(name="newcorp", org_ids=["t1"]), SeedOrg(name="globex")]

        assert seed_orgs(
            stores=OrgStores(groups=groups, keys=keys),
            registry=registry,
            seeds=seeds,
            hunts=_Hunts(),
        ) == ["globex"]

        assert registry.get("newcorp") is None
        [(message, fields)] = warnings
        assert "not seeded" in message
        assert fields["org"] == "newcorp"


# Far apart, so the check is told by which of the two it waited.
_READ_SECONDS = 0.5
_WRITE_SECONDS = 10.0
_READ_BOUND_SECONDS = 5.0


@pytest.fixture
def silent_forge(monkeypatch) -> Iterator[str]:
    """A URL whose listener completes the handshake and then never answers."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/deploy.git"
    finally:
        listener.close()


def test_a_forge_that_never_answers_holds_the_seed_for_the_read_bound_only(
    groups, keys, registry, tmp_path, silent_forge
):
    """The check runs before the engine serves anything, so a write's budget here holds startup."""
    from dulwich import porcelain
    from support.deploy_remote import seeded_remote

    from dfe_engine.gitcrud import GitCrud, default_registry
    from dfe_engine.gitops.repo import GitopsRepo
    from dfe_engine.hunts.deploy_repo import DeployRepoStore
    from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
    from dfe_engine.settings import GitopsReadSettings, GitopsWriteSettings

    remote, branch = seeded_remote(tmp_path)
    porcelain.clone(str(remote), str(tmp_path / "deploy"), branch=branch.encode())
    clone = GitopsRepo(
        local_path=str(tmp_path / "deploy"),
        repo_url=silent_forge,
        branch=branch,
        push=True,
        read=GitopsReadSettings(timeout_seconds=_READ_SECONDS),
        write=GitopsWriteSettings(timeout_seconds=_WRITE_SECONDS, budget_seconds=0.0),
    )
    store = DeployRepoStore(
        GitCrud(clone, default_registry()), "hunts", environment="production", mode="team"
    )
    hunts = HuntConfigRegistry(deploy_repo=store)

    started = time.monotonic()
    created = seed_orgs(
        stores=OrgStores(groups=groups, keys=keys),
        registry=registry,
        seeds=[SeedOrg(name="newcorp", org_ids=["t1"])],
        hunts=hunts,
    )

    assert time.monotonic() - started < _READ_BOUND_SECONDS
    assert created == []
    assert registry.get("newcorp") is None
