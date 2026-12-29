#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_breakglass_first_login.py
#  Purpose:      First-login model - posture gate, two-account seed, break-glass hash
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The engine half of the first-login model (dfe-engine#298).

Every password here is generated at import. ``changeme`` is the one literal, and
only where it is the subject: it is the string the gate refuses. A test that
hardcodes a passing password reads as a credential to a secret scanner and to
whoever copies the fixture next.
"""

import secrets
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from dulwich import porcelain
from dulwich.client import FetchPackResult, SendPackResult
from dulwich.objects import Blob, Commit, Tree
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.auth import (
    account_durability,
    admin_retirement,
    auth_settings,
    breakglass,
    recovery_tokens,
)
from dfe_engine.auth.accounts import AccountStore, hash_password
from dfe_engine.auth.bootstrap import (
    DefaultCredentialsError,
    admin_account_password,
    bootstrap_auth,
    default_credentials_in_use,
    require_admin_password,
    require_hashable_passwords,
)
from dfe_engine.auth.deployment_hints import (
    DOCKER,
    KUBERNETES,
    LOCAL,
    credential_fetch_command,
    detect_deploy_kind,
    rotation_store_command,
)
from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.engine import DeployRepoBusyError, ResourceNotFoundError
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitops.dulwich_auth import RedactingErrStream
from dfe_engine.gitops.repo import GitopsRepo, read_scope
from dfe_engine.settings import LocalAuthSettings, SeedAccount, _get_env_overrides
from dfe_engine.yaml_utils import yaml_load, yaml_load_string
from tests.support.breakglass_switch import set_enabled as switch_breakglass
from tests.support.merge_commits import make_head_a_merge
from tests.support.present import present

MINTED_ADMIN = secrets.token_urlsafe(16)
MINTED_BREAKGLASS = secrets.token_urlsafe(16)
MINTED_SEED = secrets.token_urlsafe(16)
# The password an unset config issues to the admin.
SHIPPED_DEFAULT = admin_account_password()


_AUTH_YAML = "governance/settings/auth.yaml"
_DOES_NOT_LOAD = "a: 2020-99-99\n"


@pytest.fixture
def crud(tmp_path: Path) -> GitCrud:
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    return GitCrud(repo, default_registry())


# -- The posture gate -----------------------------------------


class TestPostureGate:
    @pytest.mark.parametrize("env", ["production", "prod", "staging", ""])
    def test_default_password_refuses_outside_a_dev_posture(self, env):
        with pytest.raises(DefaultCredentialsError) as exc:
            require_admin_password("changeme", env)
        assert "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD" in str(exc.value)
        assert "DFE_ENGINE_ENV" in str(exc.value)

    @pytest.mark.parametrize("env", ["production", "prod", "staging"])
    def test_unset_password_refuses_outside_a_dev_posture(self, env):
        with pytest.raises(DefaultCredentialsError):
            require_admin_password("", env)

    @pytest.mark.parametrize("env", ["dev", "development", "local", "test", "ci"])
    def test_dev_posture_runs_on_the_default(self, env):
        require_admin_password(SHIPPED_DEFAULT, env)
        require_admin_password("", env)

    @pytest.mark.parametrize("env", ["production", "dev"])
    def test_a_minted_password_passes_in_any_posture(self, env):
        require_admin_password(MINTED_ADMIN, env)

    @pytest.mark.parametrize("env", ["production", "dev"])
    def test_a_retired_admin_starts_with_no_password_at_all(self, env):
        """The point of retiring: the operator deletes the injected credential."""
        require_admin_password("", env, retired=True)

    def test_default_credentials_predicate(self):
        assert default_credentials_in_use("") is True
        assert default_credentials_in_use("changeme") is True
        assert default_credentials_in_use(MINTED_ADMIN) is False

    @pytest.mark.parametrize("padded", ["changeme\n", " changeme", "changeme \t", "   ", "\n"])
    def test_the_predicate_strips_before_comparing(self, padded):
        """A Secret, a heredoc or an .env line all deliver the default with whitespace on it."""
        assert default_credentials_in_use(padded) is True
        with pytest.raises(DefaultCredentialsError):
            require_admin_password(padded, "production")


class TestHashablePasswords:
    """bcrypt refuses more than 72 bytes, so the boot reconcile could never issue a longer one."""

    def test_passwords_within_the_limit_start(self):
        seed = SeedAccount(username="ops", password="x" * 72)
        require_hashable_passwords("y" * 72, [seed])
        require_hashable_passwords("", [SeedAccount(username="unusable")])

    @pytest.mark.parametrize(
        "password", ["x" * 73, "é" * 37], ids=["73-bytes", "74-bytes-in-37-chars"]
    )
    def test_an_admin_password_over_the_limit_names_its_setting(self, password):
        with pytest.raises(DefaultCredentialsError) as exc:
            require_hashable_passwords(password, [])
        assert "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD" in str(exc.value)
        assert password not in str(exc.value)

    def test_a_seed_password_over_the_limit_names_the_account(self):
        long = "z" * 73
        with pytest.raises(DefaultCredentialsError) as exc:
            require_hashable_passwords(MINTED_ADMIN, [SeedAccount(username="ops", password=long)])
        assert "seed_accounts[ops]" in str(exc.value)
        assert long not in str(exc.value)


# -- One seed path, reconciled on every boot ------------------


class TestAdminSeed:
    def test_admin_password_reconciles_on_every_boot(self, tmp_path: Path):
        auth_dir = tmp_path / "auth"
        bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)

        # A rebuild with a rotated config password: config wins, as for a seed account.
        rotated = MINTED_ADMIN + "-rotated"
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=rotated)

        assert store.verify_password("admin", rotated)
        assert not store.verify_password("admin", MINTED_ADMIN)

    def test_the_admin_is_issued_with_a_forced_change(self, tmp_path: Path):
        store, *_ = bootstrap_auth(tmp_path / "auth", default_admin_password=MINTED_ADMIN)

        admin = present(store.get("admin"))
        assert admin.password_change_required is True
        assert store.verify_password("admin", MINTED_ADMIN)
        assert admin.seeded_password_hash == admin.password_hash

    def test_an_issued_password_nobody_changed_still_follows_config(self, tmp_path: Path):
        auth_dir = tmp_path / "auth"
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)
        store.reset_password("admin", MINTED_ADMIN + "-issued-again", change_required=True)

        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)

        assert store.verify_password("admin", MINTED_ADMIN)
        assert present(store.get("admin")).password_change_required is True

    def test_the_owners_change_survives_the_next_boot(self, tmp_path: Path):
        auth_dir = tmp_path / "auth"
        own = MINTED_ADMIN + "-the-owners-own"
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)
        store.reset_password("admin", own)

        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)

        assert store.verify_password("admin", own)
        assert not store.verify_password("admin", MINTED_ADMIN)
        assert present(store.get("admin")).password_change_required is False

    def test_a_rotated_injected_password_is_issued_again(self, tmp_path: Path):
        """A new value in the secret store is a new issue, so the change is due again."""
        auth_dir = tmp_path / "auth"
        rotated = MINTED_ADMIN + "-rotated"
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)
        store.reset_password("admin", MINTED_ADMIN + "-the-owners-own")

        store, *_ = bootstrap_auth(auth_dir, default_admin_password=rotated)

        assert store.verify_password("admin", rotated)
        assert present(store.get("admin")).password_change_required is True

    def test_the_owners_password_written_back_into_config_is_kept(self, tmp_path: Path):
        """A deployment that records the owner's new password as the injected one has not rotated it."""
        auth_dir = tmp_path / "auth"
        own = MINTED_ADMIN + "-the-owners-own"
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)
        store.reset_password("admin", own)
        owners_hash = present(store.get("admin")).password_hash

        store, *_ = bootstrap_auth(auth_dir, default_admin_password=own)

        admin = present(store.get("admin"))
        assert admin.password_change_required is False
        assert admin.password_hash == owners_hash
        assert store.verify_password("admin", own)

    def test_recording_the_owners_password_does_not_reissue_it_on_recreate(
        self, tmp_path: Path, crud
    ):
        """Each recreate rebuilds the store from the deploy repo and boots on the recorded password."""
        own = MINTED_ADMIN + "-the-owners-own"
        store, *_ = bootstrap_auth(
            tmp_path / "auth", default_admin_password=MINTED_ADMIN, gitcrud=crud
        )
        store.reset_password("admin", own)
        owners_hash = present(store.get("admin")).password_hash
        account_durability.publish_direct(
            crud, present(store.get("admin")), summary="reset password"
        )

        for recreate in range(3):
            store, *_ = bootstrap_auth(
                tmp_path / f"recreated-{recreate}", default_admin_password=own, gitcrud=crud
            )
            assert present(store.get("admin")).password_change_required is False
            assert present(store.get("admin")).password_hash == owners_hash

        assert crud.get("accounts", "admin")["password_hash"] == owners_hash

    def test_an_admin_from_before_the_flag_is_issued_a_forced_change(self, tmp_path: Path):
        """An upgraded deployment's admin has no flag and no digest, yet serves the minted value."""
        auth_dir = tmp_path / "auth"
        AccountStore(auth_dir / "accounts").create(
            "admin", MINTED_ADMIN, groups=["dfe-admins"], allow_protected=True
        )

        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN)

        assert store.verify_password("admin", MINTED_ADMIN)
        assert present(store.get("admin")).password_change_required is True

    def test_the_owners_change_survives_a_rebuilt_store(self, tmp_path: Path, crud):
        """The deploy repo carries the owner's hash and the cleared flag through a rebuild."""
        own = MINTED_ADMIN + "-the-owners-own"
        store, *_ = bootstrap_auth(
            tmp_path / "auth", default_admin_password=MINTED_ADMIN, gitcrud=crud
        )
        store.reset_password("admin", own)
        account_durability.publish_direct(
            crud, present(store.get("admin")), summary="reset password"
        )

        store, *_ = bootstrap_auth(
            tmp_path / "rebuilt-auth", default_admin_password=MINTED_ADMIN, gitcrud=crud
        )

        assert store.verify_password("admin", own)
        assert present(store.get("admin")).password_change_required is False

    def test_named_seeds_are_not_issued_a_forced_change(self, tmp_path: Path):
        seeds = [SeedAccount(username="kay", password=MINTED_SEED, groups=["dfe-viewers"])]

        store, *_ = bootstrap_auth(
            tmp_path / "auth", default_admin_password=MINTED_ADMIN, seed_accounts=seeds
        )

        assert present(store.get("kay")).password_change_required is False

    def test_the_hash_is_stable_across_boots_after_a_rotation(self, tmp_path: Path, crud):
        """The reconciled hash reaches the deploy repo, so hydration stops re-minting.

        Unpublished, the deploy repo keeps the pre-rotation hash. Hydration puts it
        back on the next boot and the reconcile resets it again, minting a fresh
        bcrypt hash every boot and leaving the durable copy permanently superseded.
        """
        auth_dir = tmp_path / "auth"
        rotated = MINTED_ADMIN + "-rotated"
        bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN, gitcrud=crud)

        hashes = set()
        for _ in range(3):
            store, *_ = bootstrap_auth(auth_dir, default_admin_password=rotated, gitcrud=crud)
            hashes.add(present(store.get("admin")).password_hash)

        assert len(hashes) == 1, "the admin hash is re-minted on every boot"
        assert crud.get("accounts", "admin")["password_hash"] == hashes.pop()
        assert store.verify_password("admin", rotated)

    def test_admin_and_named_seeds_share_the_one_path(self, tmp_path: Path):
        seeds = [SeedAccount(username="kay", password=MINTED_SEED, groups=["dfe-viewers"])]

        store, groups, *_ = bootstrap_auth(
            tmp_path / "auth", default_admin_password=MINTED_ADMIN, seed_accounts=seeds
        )

        assert store.verify_password("admin", MINTED_ADMIN)
        assert store.verify_password("kay", MINTED_SEED)
        assert "admin" in present(groups.get("dfe-admins")).members


# -- An operator-managed admin password -----------------------

OWNERS_OWN = MINTED_ADMIN + "-the-owners-own"

# Each boot rebuilds the live store from the deploy repo, as a recreated pod does.
# Columns: the managed flag per boot, a password the owner sets after the first
# boot, then the admin's password and forced change after the last boot.
_MANAGED_BOOTS = [
    pytest.param([False], None, MINTED_ADMIN, True, id="off"),
    pytest.param([True], None, MINTED_ADMIN, False, id="on-fresh-store"),
    pytest.param([False, True], OWNERS_OWN, MINTED_ADMIN, False, id="on-after-owners-change"),
    pytest.param([False, True], None, MINTED_ADMIN, False, id="on-with-change-required"),
    pytest.param([True, False], None, MINTED_ADMIN, True, id="on-then-off"),
    pytest.param([False, True, False], OWNERS_OWN, MINTED_ADMIN, True, id="changed-on-then-off"),
]


class TestManagedAdminPassword:
    @pytest.mark.parametrize(("boots", "owner_sets", "live", "change_required"), _MANAGED_BOOTS)
    def test_the_admin_after_each_boot(
        self, tmp_path: Path, crud, boots, owner_sets, live, change_required
    ):
        for boot, managed in enumerate(boots):
            store, *_ = bootstrap_auth(
                tmp_path / f"auth-{boot}",
                default_admin_password=MINTED_ADMIN,
                admin_password_managed=managed,
                gitcrud=crud,
            )
            if boot == 0 and owner_sets:
                store.reset_password("admin", owner_sets)
                admin = present(store.get("admin"))
                account_durability.publish_direct(crud, admin, summary="reset password")

        admin = present(store.get("admin"))
        assert store.verify_password("admin", live)
        assert admin.password_change_required is change_required
        assert crud.get("accounts", "admin")["password_change_required"] is change_required
        if boots[-1]:
            assert admin.seeded_password_hash == ""

    def test_the_default_password_is_still_refused_outside_dev(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD", SHIPPED_DEFAULT)
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD_MANAGED", "true")

        local = LocalAuthSettings(**_get_env_overrides()["auth"]["local"])

        assert local.admin_password_managed is True
        with pytest.raises(DefaultCredentialsError):
            require_admin_password(local.admin_password, "production")

    def test_a_retired_admin_is_still_skipped(self, tmp_path: Path, crud):
        store, *_ = bootstrap_auth(
            tmp_path / "auth", default_admin_password=MINTED_ADMIN, gitcrud=crud
        )
        store.reset_password("admin", OWNERS_OWN)
        account_durability.publish_direct(crud, present(store.get("admin")), summary="reset")
        admin_retirement.set_retired(crud, "kaz")

        store, *_ = bootstrap_auth(
            tmp_path / "rebuilt-auth",
            default_admin_password=MINTED_ADMIN,
            admin_password_managed=True,
            gitcrud=crud,
        )

        admin = present(store.get("admin"))
        assert admin.enabled is False
        assert store.verify_password("admin", OWNERS_OWN)


# -- The break-glass hash, round-tripped through gitcrud ------


class TestBreakGlassHash:
    def test_hash_is_minted_into_gitcrud_and_seeds_the_account(self, tmp_path: Path, crud):
        store, groups, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )

        committed = crud.get(breakglass.CLASS, breakglass.NAME)["breakglass"]["password_hash"]
        assert committed.startswith("$2")
        assert store.verify_password(breakglass.USERNAME, MINTED_BREAKGLASS)
        assert breakglass.USERNAME in present(groups.get(breakglass.GROUP)).members
        assert present(store.get(breakglass.USERNAME)).email == "breakglass@dfe.local"
        # Break-glass keeps its own first-login rules: it is never issued a forced change.
        assert present(store.get(breakglass.USERNAME)).password_change_required is False

    def test_an_admin_group_linked_by_id_alone_still_boots_both_recovery_credentials(
        self, tmp_path: Path, crud
    ):
        """Earlier docs told operators to link dfe-admins this way, so the boot must survive it."""
        groups_dir = tmp_path / "auth" / "groups"
        groups_dir.mkdir(parents=True)
        (groups_dir / "dfe-admins.yaml").write_text(
            "roles: [admin]\nmembers: [admin, breakglass]\nsource_id: Admins\n", encoding="utf-8"
        )
        (groups_dir / "dfe-viewers.yaml").write_text(
            "roles: [data_viewer]\nmembers: []\n", encoding="utf-8"
        )

        store, groups, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )

        assert groups.resolve_roles_for_member("admin") == ["admin"]
        assert groups.resolve_roles_for_member(breakglass.USERNAME) == ["admin"]
        assert "dfe-admins" in present(store.get("admin")).groups
        assert present(groups.get("dfe-admins")).source_id == ""

    def test_break_glass_email_is_backfilled_when_missing(self, tmp_path: Path, crud):
        store, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )
        store.update(breakglass.USERNAME, email="")

        store, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
        )
        assert present(store.get(breakglass.USERNAME)).email == "breakglass@dfe.local"

    def test_recovery_email_seeds_admin_and_breakglass(self, tmp_path: Path, crud):
        store, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
            recovery_email="ops@example.com",
        )

        assert present(store.get("admin")).email == "ops@example.com"
        assert present(store.get(breakglass.USERNAME)).email == "ops@example.com"

    def test_recovery_email_reconciles_breakglass_over_fallback(self, tmp_path: Path, crud):
        auth_dir = tmp_path / "auth"
        store, *_ = bootstrap_auth(
            auth_dir,
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )
        assert present(store.get(breakglass.USERNAME)).email == "breakglass@dfe.local"

        store, *_ = bootstrap_auth(
            auth_dir,
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            recovery_email="ops@example.com",
        )
        assert present(store.get("admin")).email == "ops@example.com"
        assert present(store.get(breakglass.USERNAME)).email == "ops@example.com"

    def test_the_committed_hash_survives_a_rebuilt_store(self, tmp_path: Path, crud):
        bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )

        # A rebuilt pod: empty auth dir, same deploy repo, no configured password.
        store, *_ = bootstrap_auth(
            tmp_path / "rebuilt-auth", default_admin_password=MINTED_ADMIN, gitcrud=crud
        )

        assert store.verify_password(breakglass.USERNAME, MINTED_BREAKGLASS)

    def test_a_configured_password_is_ignored_once_a_hash_exists(self, tmp_path: Path, crud):
        bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )

        store, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS + "-a-later-edit",
        )

        assert store.verify_password(breakglass.USERNAME, MINTED_BREAKGLASS)
        assert not store.verify_password(breakglass.USERNAME, MINTED_BREAKGLASS + "-a-later-edit")

    def test_putting_the_committed_hash_back_ends_the_accounts_sessions(self, tmp_path: Path, crud):
        """A change still under review moves the live hash off main's, and the boot moves it back."""
        auth_dir = tmp_path / "auth"
        store, *_ = bootstrap_auth(
            auth_dir,
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )
        on_main = present(store.get(breakglass.USERNAME)).session_marker()
        store.reset_password(breakglass.USERNAME, secrets.token_urlsafe(16))

        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN, gitcrud=crud)

        assert store.verify_password(breakglass.USERNAME, MINTED_BREAKGLASS)
        assert present(store.get(breakglass.USERNAME)).session_marker() != on_main

    def test_no_gitcrud_means_no_break_glass_account(self, tmp_path: Path):
        store, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            breakglass_password=MINTED_BREAKGLASS,
        )

        assert store.get(breakglass.USERNAME) is None

    def test_enabled_defaults_true(self, crud):
        assert breakglass.is_enabled(crud) is True

    def test_an_unreadable_settings_file_leaves_recovery_open(self, crud):
        path = crud.repo_path / "governance" / "settings" / "auth.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{{ not: yaml\n")

        assert breakglass.is_enabled(crud) is True
        assert breakglass.stored_hash(crud) == ""

    @pytest.mark.parametrize("content", ["{{ not: yaml\n", "- a\n", _DOES_NOT_LOAD])
    @pytest.mark.parametrize("merged_into", [None, "main", "a clone that was behind"])
    def test_the_newest_settings_that_load_hold_behind_a_file_that_does_not(
        self, crud, content, merged_into
    ):
        switch_breakglass(crud, True, "tester")
        behind = present(crud.head_revision())
        switch_breakglass(crud, False, "tester")
        admin_retirement.set_retired(crud, "tester")
        main = present(crud.head_revision())
        crud.repo.publish({_AUTH_YAML: content}, "edit")
        if merged_into is not None:
            parents = [main, behind] if merged_into == "main" else [behind, main]
            make_head_a_merge(crud.repo_path, parents)

        assert breakglass.is_enabled(crud) is False
        assert admin_retirement.is_retired(crud) is True

    @pytest.mark.parametrize("main_first", [True, False])
    @pytest.mark.parametrize(
        ("main", "merged", "expected"),
        [
            (
                "breakglass: {enabled: false, password_hash: a}\nadmin_retired: true\n",
                "breakglass: {enabled: true, password_hash: b}\n",
                (False, "", True),
            ),
            (
                "breakglass: {password_hash: a}\n",
                "breakglass: {enabled: false, password_hash: a}\nadmin_retired: true\n",
                (False, "a", True),
            ),
            ("breakglass: {password_hash: a}\n", "note: x\n", (True, "", False)),
            (None, "breakglass: {password_hash: b}\n", (True, "", False)),
        ],
        ids=["all differ", "one hash", "no hash in one", "no file on main"],
    )
    def test_a_merge_that_does_not_load_takes_the_strictest_of_the_settings_behind_it(
        self, crud, main, merged, expected, main_first
    ):
        parents = []
        for content in (main, merged):
            file = "README.md" if content is None else _AUTH_YAML
            crud.repo.publish({file: content or "x\n"}, "edit")
            parents.append(present(crud.head_revision()))
        crud.repo.publish({_AUTH_YAML: _DOES_NOT_LOAD}, "merge")
        make_head_a_merge(crud.repo_path, parents if main_first else parents[::-1])

        assert (
            breakglass.is_enabled(crud),
            breakglass.stored_hash(crud),
            admin_retirement.is_retired(crud),
        ) == expected

    def test_a_version_that_does_not_load_is_parsed_once_for_all_the_commits_that_have_it(
        self, crud, monkeypatch
    ):
        switch_breakglass(crud, False, "tester")
        crud.repo.publish({_AUTH_YAML: _DOES_NOT_LOAD}, "edit")
        for number in range(5):
            crud.repo.publish({"README.md": f"{number}\n"}, "edit")
        parsed = []
        load = auth_settings.yaml_load_string
        monkeypatch.setattr(
            auth_settings,
            "yaml_load_string",
            lambda content: parsed.append(content) or load(content),
        )

        assert breakglass.is_enabled(crud) is False
        assert parsed.count(_DOES_NOT_LOAD) == 1

    @pytest.mark.parametrize(
        ("written", "reads"),
        [
            ("true", True),
            ("True", True),
            ("on", True),
            ("ON", True),
            ("'on'", True),
            ("yes", True),
            ("Yes", True),
            ('"yes"', True),
            ("'True'", True),
            ("false", False),
            ("FALSE", False),
            ("off", False),
            ("Off", False),
            ("'off'", False),
            ("no", False),
            ("NO", False),
            ('"no"', False),
            ("'false'", False),
            ("0", False),
            ("1", True),
            ("", None),
            ("null", None),
            ("[]", None),
            ("''", None),
            ("2", None),
            ("disabled", None),
            ("' no '", None),
        ],
    )
    @pytest.mark.parametrize("before", [True, False])
    def test_a_switch_reads_as_its_word_and_any_other_value_the_strict_way(
        self, crud, written, reads, before
    ):
        for value in (str(before).lower(), written):
            content = (
                f"breakglass:\n  password_hash: a\n  enabled: {value}\nadmin_retired: {value}\n"
            )
            crud.repo.publish({_AUTH_YAML: content}, "edit")

        assert breakglass.is_enabled(crud) is (reads is True)
        # A blank admin_retired reads as left out.
        blank = written in ("", "null")
        assert admin_retirement.is_retired(crud) is (reads is not False and not blank)
        assert breakglass.stored_hash(crud) == "a"

    def test_a_break_glass_section_that_is_no_mapping_turns_the_account_off(self, crud):
        switch_breakglass(crud, True, "tester")
        crud.repo.publish({_AUTH_YAML: "breakglass: off\nadmin_retired: no\n"}, "edit")

        assert breakglass.is_enabled(crud) is False
        assert admin_retirement.is_retired(crud) is False

    @pytest.mark.parametrize(
        ("content", "field", "named", "enabled"),
        [
            ("breakglass:\n  enabled: sesame\n", "key", "breakglass.enabled", False),
            ("breakglass.enabled: sesame\n", "keys", "breakglass.enabled", True),
            ("Breakglass:\n  enabled: sesame\n", "keys", "Breakglass", True),
            ("breakglass:\n  Enabled: sesame\n", "keys", "breakglass.Enabled", True),
            ("breakglass:\nenabled: sesame\n1: sesame\n", "keys", "1, enabled", True),
            ("recovery_tokens: {}\nBreakglass: sesame\n", "keys", "Breakglass", True),
        ],
    )
    def test_an_unknown_value_or_key_is_logged_once_and_never_the_value(
        self, crud, audit_events, content, field, named, enabled
    ):
        auth_settings._warn_once.cache_clear()
        crud.repo.publish({_AUTH_YAML: content}, "edit")

        for _ in range(2):
            assert breakglass.is_enabled(crud) is enabled

        assert [event[field] for event in audit_events if field in event] == [named]
        assert "sesame" not in str(audit_events)

    @pytest.mark.parametrize("content", [_DOES_NOT_LOAD, 'note: "a\\x85b"\n'])
    def test_a_retirement_is_refused_beside_settings_that_cannot_take_it(self, crud, content):
        crud.repo.publish({_AUTH_YAML: content}, "edit")
        before = crud.head_revision()

        with pytest.raises(auth_settings.AuthSettingsError, match=_AUTH_YAML):
            admin_retirement.set_retired(crud, "tester")

        assert crud.head_revision() == before


# -- Two replicas, one deploy repo ----------------------------


_USE_YAML = "governance/settings/recovery_token_use.yaml"


def _shared_deploy_repo(tmp_path: Path) -> tuple[str, str]:
    """A bare deploy repo with one commit, and the branch it lives on."""
    remote = tmp_path / "remote.git"
    porcelain.init(str(remote), bare=True)
    seed = tmp_path / "seed"
    porcelain.clone(str(remote), str(seed))
    (seed / "README").write_text("seed\n", encoding="utf-8")
    porcelain.add(str(seed), paths=[str(seed / "README")])
    porcelain.commit(str(seed), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), str(remote), f"refs/heads/{branch}".encode())
    return str(remote), branch


def _replica(tmp_path: Path, name: str, remote: str, branch: str) -> GitCrud:
    """A replica's own clone of the shared deploy repo."""
    repo = GitopsRepo(local_path=str(tmp_path / name), repo_url=remote, branch=branch, push=True)
    return GitCrud(repo, default_registry())


class TestTwoReplicas:
    """Two engine replicas boot together against one deploy repo (dfe-engine#346)."""

    def test_the_second_replica_adopts_the_committed_hash(self, tmp_path: Path):
        remote, branch = _shared_deploy_repo(tmp_path)
        first = _replica(tmp_path, "a", remote, branch)
        second = _replica(tmp_path, "b", remote, branch)

        minted = breakglass.mint_hash(first, MINTED_BREAKGLASS)
        # The second replica's clone predates the mint, so only the remote has it.
        adopted = breakglass.mint_hash(second, MINTED_BREAKGLASS)

        assert adopted == minted

    def test_one_break_glass_hash_reaches_the_deploy_repo(self, tmp_path: Path):
        remote, branch = _shared_deploy_repo(tmp_path)
        first = _replica(tmp_path, "a", remote, branch)
        second = _replica(tmp_path, "b", remote, branch)

        minted = breakglass.mint_hash(first, MINTED_BREAKGLASS)
        breakglass.mint_hash(second, MINTED_BREAKGLASS)

        check = tmp_path / "check"
        porcelain.clone(remote, str(check))
        doc = yaml_load(check / "governance" / "settings" / "auth.yaml")
        assert doc["breakglass"]["password_hash"] == minted


# -- Recovery tokens ------------------------------------------


def _issue(crud: GitCrud, count: int, actor: str) -> recovery_tokens.IssuedSet:
    """A set of *count* tokens, committed straight to main."""
    issued = recovery_tokens.new_set(count, actor)
    recovery_tokens.write_set(crud, issued, actor)
    return issued


def _on_review(tmp_path: Path, branch: str) -> dict:
    """The auth settings the review *branch* on the shared remote carries."""
    with Repo(str(tmp_path / "remote.git")) as repo:
        head = repo[repo.refs[Ref(f"refs/heads/{branch}".encode())]]
        assert isinstance(head, Commit)
        tree = repo[head.tree]
        assert isinstance(tree, Tree)
        _, sha = tree.lookup_path(repo.__getitem__, b"governance/settings/auth.yaml")
        blob = repo[sha]
        assert isinstance(blob, Blob)
        return yaml_load_string(blob.data.decode())


class TestRecoveryTokens:
    """Single-use tokens whose hashes sit beside the break-glass hash (#347)."""

    def test_a_token_opens_again_until_it_has_an_admin(self, crud):
        issued = _issue(crud, 2, "alice")

        first = present(recovery_tokens.redeem(crud, issued.tokens[0]))
        second = present(recovery_tokens.redeem(crud, issued.tokens[0]))

        assert (first.remaining, second.remaining) == (1, 1)
        assert recovery_tokens.status(crud).remaining == 2
        assert not recovery_tokens.session_live(crud, first.token_id, first.marker)
        assert recovery_tokens.session_live(crud, second.token_id, second.marker)

        _bound(crud, second, "ops")

        assert recovery_tokens.redeem(crud, issued.tokens[0]) is None
        assert recovery_tokens.status(crud).remaining == 1

    @pytest.mark.parametrize("admin", ["null", '""'])
    def test_an_entry_with_an_empty_admin_binds_the_name_asked_for(self, crud, admin):
        token_id = recovery_tokens.token_id_of(_issue(crud, 1, "alice").tokens[0])
        entry = f"{{used_at: x, session: m, admin: {admin}}}"
        crud.repo.publish({_USE_YAML: f"'{token_id}': {entry}\n"}, "edit")

        assert recovery_tokens.bound_admin(crud, token_id) == ""
        assert recovery_tokens.bind_session(crud, token_id, "m", "ops", "tester") == "ops"

    def test_the_set_shares_the_file_with_the_break_glass_hash(self, crud):
        breakglass.mint_hash(crud, MINTED_BREAKGLASS)
        _issue(crud, 1, "alice")

        doc = crud.get(breakglass.CLASS, breakglass.NAME)

        assert doc["breakglass"]["password_hash"]
        assert len(doc["recovery_tokens"]["tokens"]) == 1

    def test_a_new_set_revokes_the_old_tokens_and_their_sessions(self, crud):
        old = _issue(crud, 2, "alice")
        opened = recovery_tokens.redeem(crud, old.tokens[0])
        assert opened is not None

        _issue(crud, 2, "alice")

        assert recovery_tokens.redeem(crud, old.tokens[1]) is None
        assert not recovery_tokens.session_live(crud, opened.token_id, opened.marker)

    def test_ending_a_bound_session_leaves_the_token_spent(self, crud):
        issued = _issue(crud, 1, "alice")
        opened = present(recovery_tokens.redeem(crud, issued.tokens[0]))
        _bound(crud, opened, "ops")

        recovery_tokens.end_session(crud, opened.token_id, "tester")

        assert not recovery_tokens.session_live(crud, opened.token_id, opened.marker)
        assert recovery_tokens.redeem(crud, issued.tokens[0]) is None

    @pytest.mark.parametrize("count", [0, -1, recovery_tokens.MAX_SET + 1])
    def test_a_set_size_out_of_range_is_refused(self, crud, count):
        with pytest.raises(ValueError, match="1 to"):
            _issue(crud, count, "alice")

    def test_no_set_means_no_token_works(self, crud):
        assert recovery_tokens.redeem(crud, "dfe_rt_00000000_" + "0" * 64) is None
        assert recovery_tokens.status(crud).issued == 0

    def test_a_stale_replica_cannot_reopen_a_spent_token(self, tmp_path: Path):
        remote, branch = _shared_deploy_repo(tmp_path)
        first = _replica(tmp_path, "a", remote, branch)
        token = _issue(first, 1, "alice").tokens[0]
        second = _StaleOnce(_replica(tmp_path, "b", remote, branch))

        won = present(recovery_tokens.redeem(first, token))
        _bound(first, won, "ops")
        # The second replica's first read predates the binding, so only its commit can tell.
        lost = recovery_tokens.redeem(second, token)

        assert lost is None
        assert second.stale_reads == 1
        assert recovery_tokens.status(first).remaining == 0


class TestRecoveryTokenWritesOnAStaleView:
    """A replica reading auth.yaml before a peer's commit must not write its old view back."""

    def _replicas(self, tmp_path: Path) -> tuple[GitCrud, GitCrud]:
        remote, branch = _shared_deploy_repo(tmp_path)
        return _replica(tmp_path, "a", remote, branch), _replica(tmp_path, "b", remote, branch)

    def test_ending_a_session_cannot_put_a_rotated_set_back(self, tmp_path: Path):
        first, second = self._replicas(tmp_path)
        old = _issue(first, 2, "alice")
        opened = recovery_tokens.redeem(first, old.tokens[0])
        assert opened is not None
        with read_scope():
            # The second replica's view of the deploy repo is taken here, before the rotation.
            assert recovery_tokens.status(second).issued == 2
            new = _issue(first, 2, "alice")
            recovery_tokens.end_session(second, opened.token_id, "tester")

        assert recovery_tokens.redeem(first, old.tokens[1]) is None
        assert recovery_tokens.redeem(first, new.tokens[0]) is not None

    def test_a_set_sent_to_review_does_not_undo_a_peers_change(self, tmp_path: Path):
        first, second = self._replicas(tmp_path)
        _issue(first, 1, "alice")
        with read_scope():
            assert recovery_tokens.status(second).issued == 1
            minted = breakglass.mint_hash(first, MINTED_BREAKGLASS)
            issued = recovery_tokens.new_set(1, "alice")
            recovery_tokens.write_set(second, issued, "alice", branch="review/tokens")

        assert _on_review(tmp_path, "review/tokens")["breakglass"]["password_hash"] == minted

    def test_a_hash_sent_to_review_does_not_undo_a_peers_change(self, tmp_path: Path):
        first, second = self._replicas(tmp_path)
        _issue(first, 1, "alice")
        with read_scope():
            assert recovery_tokens.status(second).issued == 1
            admin_retirement.set_retired(first, "kaz")
            account_durability.publish_breakglass_hash(
                second,
                None,
                environment="production",
                mode="team",
                digest=hash_password(MINTED_BREAKGLASS),
                summary="reset password",
                actor="kaz",
            )

        heads = porcelain.ls_remote(str(tmp_path / "remote.git")).refs
        (branch,) = [
            ref.decode().removeprefix("refs/heads/")
            for ref in heads
            if ref.startswith(b"refs/heads/dfe/")
        ]
        assert _on_review(tmp_path, branch)["admin_retired"] is True

    def test_a_peers_mint_between_the_read_and_the_write_is_adopted(self, tmp_path: Path):
        first, second = self._replicas(tmp_path)
        peers: list[str] = []

        class _PeerMintsAfterTheRead(GitCrud):
            def get_remote(self, cls_name: str, name: str) -> dict:
                found = super().get_remote(cls_name, name)
                if not peers:
                    peers.append(breakglass.mint_hash(first, MINTED_BREAKGLASS))
                return found

        raced = _PeerMintsAfterTheRead(second.repo, default_registry())

        adopted = breakglass.mint_hash(raced, MINTED_BREAKGLASS)

        assert adopted == peers[0]

    @staticmethod
    def _at_once[T](monkeypatch, *calls: Callable[[], T], committed_first: bool = False) -> list[T]:
        """Run *calls* together, each having read the use file before any of them writes.

        Their pushes go one at a time, as a forge applies them: dulwich's local transport
        fails a push that meets another's ref lock. A fetch takes the same turn, because
        that transport reads the refs again after copying the objects, so a push landing
        in between names a commit the fetch never sent. With *committed_first* no push
        goes out until every call has made its commit.
        """
        read = recovery_tokens._read_use
        send = GitopsRepo._send_pack
        fetch = GitopsRepo._fetch
        forge = threading.Lock()

        def _one_push_at_a_time(
            repo: GitopsRepo, refspec: bytes, errstream: RedactingErrStream, *, timeout: float
        ) -> SendPackResult:
            if committed_first and not getattr(waited, "pushing", False):
                waited.pushing = True
                all_committed.wait()
            with forge:
                return send(repo, refspec, errstream, timeout=timeout)

        def _fetch_between_pushes(
            repo: GitopsRepo, errstream: RedactingErrStream, *, timeout: float
        ) -> FetchPackResult:
            with forge:
                return fetch(repo, errstream, timeout=timeout)

        all_read = threading.Barrier(len(calls), timeout=30)
        all_committed = threading.Barrier(len(calls), timeout=30)
        waited = threading.local()

        def _read_then_wait(crud: GitCrud) -> dict:
            use = read(crud)
            if not getattr(waited, "done", False):
                waited.done = True
                all_read.wait()
            return use

        with monkeypatch.context() as patched, ThreadPoolExecutor(len(calls)) as pool:
            patched.setattr(recovery_tokens, "_read_use", _read_then_wait)
            patched.setattr(GitopsRepo, "_send_pack", _one_push_at_a_time)
            patched.setattr(GitopsRepo, "_fetch", _fetch_between_pushes)
            return [future.result(timeout=60) for future in [pool.submit(c) for c in calls]]

    def test_two_replicas_racing_bind_one_session_to_one_name(self, tmp_path, monkeypatch):
        first, second = self._replicas(tmp_path)
        opened = recovery_tokens.redeem(first, _issue(first, 1, "alice").tokens[0])
        assert opened is not None

        def _bind(crud: GitCrud, name: str) -> Callable[[], object]:
            return lambda: recovery_tokens.bind_session(
                crud, opened.token_id, opened.marker, name, "tester"
            )

        bound = self._at_once(monkeypatch, _bind(first, "ops"), _bind(second, "eve"))

        assert bound[0] == bound[1]
        assert bound[0] in {"ops", "eve"}

    def test_two_replicas_racing_end_a_session_once(self, tmp_path, monkeypatch):
        first, second = self._replicas(tmp_path)
        opened = recovery_tokens.redeem(first, _issue(first, 1, "alice").tokens[0])
        assert opened is not None

        def _end(crud: GitCrud) -> Callable[[], bool]:
            return lambda: recovery_tokens.end_session(crud, opened.token_id, "tester")

        # Both commits carry one second, and both are made before either is pushed.
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now)
        ended = self._at_once(monkeypatch, _end(first), _end(second), committed_first=True)

        assert sorted(ended) == [False, True]

    def test_two_sign_ins_with_one_token_leave_one_to_bind(self, tmp_path, monkeypatch):
        first, second = self._replicas(tmp_path)
        token = _issue(first, 1, "alice").tokens[0]

        def _redeem(crud: GitCrud) -> Callable[[], recovery_tokens.Redeemed | None]:
            return lambda: recovery_tokens.redeem(crud, token)

        opened = self._at_once(monkeypatch, _redeem(first), _redeem(second))
        one, two = (present(session) for session in opened)

        def _bind(crud: GitCrud, session: recovery_tokens.Redeemed, name: str):
            return lambda: recovery_tokens.bind_session(
                crud, session.token_id, session.marker, name, "tester"
            )

        bound = self._at_once(monkeypatch, _bind(first, one, "ops"), _bind(second, two, "eve"))

        assert [name is None for name in bound].count(True) == 1
        assert recovery_tokens.redeem(first, token) is None

    @pytest.mark.parametrize("entry", ['"used"', "{session: x}", "[]", "null"])
    def test_an_entry_that_cannot_be_read_counts_as_used(self, crud, entry):
        issued = _issue(crud, 1, "alice")
        token_id = recovery_tokens.token_id_of(issued.tokens[0])
        crud.repo.publish({_USE_YAML: f"'{token_id}': {entry}\n"}, "edit")

        assert recovery_tokens.redeem(crud, issued.tokens[0]) is None
        assert recovery_tokens.status(crud).remaining == 0

    def test_a_set_cannot_reuse_an_id(self, crud):
        first = _issue(crud, 1, "alice")
        assert recovery_tokens.redeem(crud, first.tokens[0]) is not None
        _issue(crud, 1, "alice")

        with pytest.raises(DeployRepoBusyError, match="id was taken"):
            recovery_tokens.write_set(crud, first, "alice")

    def test_a_new_set_skips_every_id_already_used(self, crud, monkeypatch):
        token = _issue(crud, 1, "alice").tokens[0]
        spent = recovery_tokens.token_id_of(token)
        assert recovery_tokens.redeem(crud, token) is not None
        # The next set drops the id, so only the use file still holds it.
        _issue(crud, 1, "alice")
        mint = recovery_tokens.mint_token
        drawn: list[str] = []

        def _spent_id_first(kind: str) -> tuple[str, str, str]:
            token_id, token, digest = mint(kind)
            drawn.append(token_id)
            return (spent, token, digest) if len(drawn) == 1 else (token_id, token, digest)

        monkeypatch.setattr(recovery_tokens, "mint_token", _spent_id_first)
        issued = recovery_tokens.new_set(1, "alice", taken=recovery_tokens.taken_ids(crud))

        assert list(issued.section["tokens"]) == drawn[1:]

    def test_the_first_set_cannot_drop_a_hash_a_peer_commits_meanwhile(self, tmp_path):
        first, second = self._replicas(tmp_path)
        read = second.get_with_revision
        minted: list[str] = []

        def _peer_mints_after_the_read(cls_name: str, name: str) -> tuple[dict, str | None]:
            try:
                return read(cls_name, name)
            except ResourceNotFoundError:
                if not minted:
                    minted.append(breakglass.mint_hash(first, MINTED_BREAKGLASS))
                raise

        second.get_with_revision = _peer_mints_after_the_read
        _issue(second, 1, "alice")

        assert breakglass.published_hash(first) == minted[0]

    def test_issuing_cannot_drop_a_peers_change_to_the_file(self, tmp_path: Path):
        first, second = self._replicas(tmp_path)
        _issue(first, 1, "alice")
        with read_scope():
            assert recovery_tokens.status(second).issued == 1
            minted = breakglass.mint_hash(first, MINTED_BREAKGLASS)
            _issue(second, 1, "alice")

        assert breakglass.published_hash(first) == minted

    @pytest.mark.parametrize(
        "writer",
        [
            pytest.param(lambda crud: breakglass.mint_hash(crud, MINTED_BREAKGLASS), id="mint"),
            pytest.param(lambda crud: admin_retirement.set_retired(crud, "kaz"), id="retire"),
            pytest.param(
                lambda crud: account_durability.publish_breakglass_hash(
                    crud,
                    None,
                    environment="dev",
                    mode="solo",
                    digest=hash_password(MINTED_BREAKGLASS),
                    summary="reset password",
                    actor="kaz",
                ),
                id="durable-hash",
            ),
        ],
    )
    def test_another_auth_writer_cannot_put_a_rotated_set_back(self, tmp_path: Path, writer):
        first, second = self._replicas(tmp_path)
        old = _issue(first, 1, "alice")
        with read_scope():
            assert recovery_tokens.status(second).issued == 1
            new = _issue(first, 1, "alice")
            writer(second)

        assert recovery_tokens.redeem(first, old.tokens[0]) is None
        assert recovery_tokens.redeem(first, new.tokens[0]) is not None

    def test_each_auth_writer_still_lands_its_own_change(self, tmp_path: Path):
        first, second = self._replicas(tmp_path)
        _issue(first, 1, "alice")
        with read_scope():
            assert recovery_tokens.status(second).issued == 1
            _issue(first, 1, "alice")
            admin_retirement.set_retired(second, "kaz")

        assert admin_retirement.is_retired(first) is True


def _bound(crud: GitCrud, session: recovery_tokens.Redeemed, name: str) -> None:
    """Bind *session* to the admin *name*, which spends its token."""
    bound = recovery_tokens.bind_session(crud, session.token_id, session.marker, name, "tester")
    assert bound == name


class _StaleOnce(GitCrud):
    """A replica whose first reads are the ones it took before a peer's write."""

    def __init__(self, crud: GitCrud) -> None:
        super().__init__(crud.repo, default_registry())
        self._snapshot = crud.get_with_revision(breakglass.CLASS, breakglass.NAME)
        self._use_read = False
        self.stale_reads = 0

    def get_with_revision(self, cls_name: str, name: str) -> tuple[dict, str | None]:
        if self.stale_reads == 0:
            self.stale_reads += 1
            return self._snapshot
        return super().get_with_revision(cls_name, name)

    def get(self, cls_name: str, name: str) -> dict:
        # No token had been used when the snapshot was taken.
        if name == recovery_tokens.USE_NAME and not self._use_read:
            self._use_read = True
            return {}
        return super().get(cls_name, name)


# -- Retiring the bootstrap admin -----------------------------


class TestRetireTheBootstrapAdmin:
    def test_the_fact_round_trips_through_the_deploy_repo(self, crud):
        assert admin_retirement.is_retired(crud) is False

        admin_retirement.set_retired(crud, "kaz")

        assert admin_retirement.is_retired(crud) is True
        assert crud.get(admin_retirement.CLASS, admin_retirement.NAME)["admin_retired"] is True

    def test_the_fact_shares_the_file_with_the_break_glass_hash(self, tmp_path: Path, crud):
        bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )

        admin_retirement.set_retired(crud, "kaz")

        doc = crud.get(breakglass.CLASS, breakglass.NAME)
        assert doc["admin_retired"] is True
        assert doc["breakglass"]["password_hash"].startswith("$2")

    def test_no_deploy_repo_means_no_retirement(self):
        assert admin_retirement.is_retired(None) is False

    def test_an_unreadable_settings_file_reads_as_not_retired(self, crud):
        path = crud.repo_path / "governance" / "settings" / "auth.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{{ not: yaml\n")

        assert admin_retirement.is_retired(crud) is False

    def test_the_seed_is_skipped_and_the_account_disabled(self, tmp_path: Path, crud):
        auth_dir = tmp_path / "auth"
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN, gitcrud=crud)
        assert present(store.get("admin")).enabled is True

        admin_retirement.set_retired(crud, "kaz")
        store, *_ = bootstrap_auth(auth_dir, default_admin_password=MINTED_ADMIN, gitcrud=crud)

        # The hash is left alone -- the disabled account is what refuses the login.
        assert present(store.get("admin")).enabled is False

    def test_a_rebuilt_store_does_not_bring_the_admin_back(self, tmp_path: Path, crud):
        bootstrap_auth(tmp_path / "auth", default_admin_password=MINTED_ADMIN, gitcrud=crud)
        admin_retirement.set_retired(crud, "kaz")

        # A rebuilt pod: empty auth dir, same deploy repo, no configured password.
        store, *_ = bootstrap_auth(tmp_path / "rebuilt-auth", gitcrud=crud)

        admin = store.get("admin")
        assert admin is None or admin.enabled is False

    def test_named_seed_accounts_still_reconcile(self, tmp_path: Path, crud):
        """Retirement is about the bootstrap admin, not the deployment's own seeds."""
        admin_retirement.set_retired(crud, "kaz")
        seeds = [SeedAccount(username="kay", password=MINTED_SEED, groups=["dfe-viewers"])]

        store, *_ = bootstrap_auth(tmp_path / "auth", gitcrud=crud, seed_accounts=seeds)

        assert store.verify_password("kay", MINTED_SEED)


class TestAnotherAdminExists:
    """The one predicate the API refuses on and the wizard enables its button from."""

    def _stores(self, tmp_path: Path, crud):
        store, groups, *_ = bootstrap_auth(
            tmp_path / "auth",
            default_admin_password=MINTED_ADMIN,
            gitcrud=crud,
            breakglass_password=MINTED_BREAKGLASS,
        )
        return store, groups

    def test_the_seeded_pair_does_not_count(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False

    def test_an_enabled_admin_group_member_counts(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is True

    def test_other_usable_admin_never_counts_breakglass(self, tmp_path: Path, crud):
        """The floor is a normal sign-in path: break-glass alone does not hold it."""
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")

        assert store.get("breakglass").enabled is True
        assert (
            admin_retirement.other_usable_admin_exists(
                store, groups, bindings={}, excluding="alice"
            )
            is False
        )

    def test_other_usable_admin_counts_the_bootstrap_admin_once_it_can_sign_in(
        self, tmp_path: Path, crud
    ):
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        store.reset_password("admin", MINTED_SEED)

        assert (
            admin_retirement.other_usable_admin_exists(
                store, groups, bindings={}, excluding="alice"
            )
            is True
        )

    def test_other_usable_admin_is_false_when_only_the_excluded_account_remains(
        self, tmp_path: Path, crud
    ):
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        store.update("admin", enabled=False, allow_protected=True)
        store.update("breakglass", enabled=False, allow_protected=True)

        assert (
            admin_retirement.other_usable_admin_exists(
                store, groups, bindings={}, excluding="alice"
            )
            is False
        )

    def test_locks_out_last_admin_on_disable_or_block(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        alice = store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        store.update("admin", enabled=False, allow_protected=True)
        store.update("breakglass", enabled=False, allow_protected=True)
        alice = store.get("alice")
        # An admin whose file does not load can't sign in, so it never counts.
        groups.add_member("dfe-admins", "aaa")
        (store._dir / "aaa.yaml").write_text("{not: [yaml")

        assert admin_retirement.locks_out_last_admin(
            alice, store, groups, bindings={}, enabled=False
        )
        assert admin_retirement.locks_out_last_admin(
            alice, store, groups, bindings={}, blocked=True
        )
        assert not admin_retirement.locks_out_last_admin(
            alice, store, groups, bindings={}, enabled=True
        )

    def test_locks_out_last_admin_by_group_loss(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        alice = store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        store.update("admin", enabled=False, allow_protected=True)
        store.update("breakglass", enabled=False, allow_protected=True)
        alice = store.get("alice")

        assert admin_retirement.locks_out_last_admin_by_group_loss(
            alice, store, groups, bindings={}, held_after=["dfe-viewers"]
        )
        assert not admin_retirement.locks_out_last_admin_by_group_loss(
            alice, store, groups, bindings={}, held_after=["dfe-admins", "dfe-viewers"]
        )

    def test_locks_out_last_admin_by_member_removals(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        store.create("bob", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        groups.add_member("dfe-admins", "bob")
        store.update("admin", enabled=False, allow_protected=True)
        store.update("breakglass", enabled=False, allow_protected=True)

        assert not admin_retirement.locks_out_last_admin_by_member_removals(
            store, groups, bindings={}, group_name="dfe-admins", removed=["alice"]
        )
        assert admin_retirement.locks_out_last_admin_by_member_removals(
            store, groups, bindings={}, group_name="dfe-admins", removed=["alice", "bob"]
        )

    def test_breakglass_never_holds_the_floor_for_a_disable(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        alice = store.get("alice")

        assert admin_retirement.locks_out_last_admin(
            alice, store, groups, bindings={}, enabled=False
        )
        assert not admin_retirement.locks_out_last_admin(
            store.get("breakglass"), store, groups, bindings={}, enabled=False
        )

    @pytest.mark.parametrize(
        ("roles", "refused"),
        [
            pytest.param(["viewer"], True, id="admin-role-removed"),
            pytest.param(["admin", "viewer"], False, id="admin-role-kept"),
        ],
    )
    def test_locks_out_last_admin_by_group_change(
        self, tmp_path: Path, crud, roles: list[str], refused: bool
    ):
        store, groups = self._stores(tmp_path, crud)
        groups.create("ops-admins", ["admin"], members=["alice"])
        store.create("alice", MINTED_SEED, groups=["ops-admins"])
        after = groups.get("ops-admins").model_copy(update={"roles": roles})

        assert (
            admin_retirement.locks_out_last_admin_by_group_change(
                store, groups, bindings={}, group_name="ops-admins", after=after
            )
            is refused
        )
        assert admin_retirement.locks_out_last_admin_by_group_change(
            store, groups, bindings={}, group_name="ops-admins", after=None
        )

    def test_a_group_change_with_no_admin_to_strand_is_not_refused(self, tmp_path: Path, crud):
        """Fresh deployment: only the seeded pair, the admin still on its issued password."""
        store, groups = self._stores(tmp_path, crud)
        groups.create("ops-admins", ["admin"], members=["alice"])
        store.create("alice", MINTED_SEED, groups=["ops-admins"])
        store.update("alice", enabled=False)

        assert not admin_retirement.locks_out_last_admin_by_group_change(
            store, groups, bindings={}, group_name="ops-admins", after=None
        )
        assert not admin_retirement.locks_out_last_admin_by_member_removals(
            store, groups, bindings={}, group_name="dfe-admins", removed=["admin"]
        )

    def test_an_admin_group_named_only_in_the_account_record_does_not_count(
        self, tmp_path: Path, crud
    ):
        """The group file is the authority: ops's own list names dfe-admins, the file does not."""
        store, groups = self._stores(tmp_path, crud)
        store.create("ops", MINTED_SEED, groups=["dfe-admins"])

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False

    def test_an_idp_account_asserting_the_admin_groups_name_does_not_count(
        self, tmp_path: Path, crud
    ):
        """A name the IdP sends links no group, so its session holds no admin role."""
        store, groups = self._stores(tmp_path, crud)
        store.create("jane-corp-com", "", groups=["dfe-admins"])
        store.update(
            "jane-corp-com", external=True, source_provider="entra", subject="jane@corp.com"
        )

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False

    def test_an_idp_account_asserting_the_id_the_admin_group_is_linked_to_counts(
        self, tmp_path: Path, crud
    ):
        """An IdP-owned account holds the groups its assertion is linked to, as a session does."""
        store, groups = self._stores(tmp_path, crud)
        groups.update("dfe-admins", source_provider="entra", source_id="dfe-admins")
        store.create("jane-corp-com", "", groups=["dfe-admins"])
        store.update(
            "jane-corp-com", external=True, source_provider="entra", subject="jane@corp.com"
        )

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is True

    def test_an_idp_account_asserting_the_admin_groups_provider_id_counts(
        self, tmp_path: Path, crud
    ):
        """Entra asserts object GUIDs, which the sync records as the group's source_id."""
        store, groups = self._stores(tmp_path, crud)
        guid = "7b1d0f3e-0000-4000-8000-000000000002"
        groups.update("dfe-admins", source_provider="entra", source_id=guid)
        store.create("jane-corp-com", "", groups=[guid])
        store.update(
            "jane-corp-com", external=True, source_provider="entra", subject="jane@corp.com"
        )

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is True

    def test_the_group_an_idp_id_is_linked_to_counts_not_the_group_of_that_name(
        self, tmp_path: Path, crud
    ):
        """Login takes the group the asserted id is linked to, so the session holds admin."""
        store, groups = self._stores(tmp_path, crud)
        groups.create("entra-analysts", roles=["data_analyst"])
        groups.update("dfe-admins", source_provider="entra", source_id="entra-analysts")
        store.create("jane-corp-com", "", groups=["entra-analysts"])
        store.update(
            "jane-corp-com", external=True, source_provider="entra", subject="jane@corp.com"
        )

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is True

    def test_a_group_linked_to_another_provider_does_not_count(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        groups.update("dfe-admins", source_provider="okta", source_id="00g-admins")
        store.create("jane-corp-com", "", groups=["00g-admins"])
        store.update(
            "jane-corp-com", external=True, source_provider="entra", subject="jane@corp.com"
        )

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False
        bound = {"entra": "okta"}
        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings=bound)

    @pytest.mark.parametrize(
        "state",
        [
            pytest.param({"enabled": False}, id="disabled"),
            pytest.param({"blocked": True}, id="blocked"),
        ],
    )
    def test_an_account_that_cannot_hold_a_session_does_not_count(
        self, tmp_path: Path, crud, state
    ):
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"])
        groups.add_member("dfe-admins", "alice")
        store.update("alice", **state)

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False

    def test_an_account_on_an_issued_password_does_not_count(self, tmp_path: Path, crud):
        """Until the change its session holds no roles, so it cannot run the deployment."""
        store, groups = self._stores(tmp_path, crud)
        store.create("alice", MINTED_SEED, groups=["dfe-admins"], change_required=True)
        groups.add_member("dfe-admins", "alice")

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False

    def test_a_user_without_the_admin_role_does_not_count(self, tmp_path: Path, crud):
        store, groups = self._stores(tmp_path, crud)
        store.create("bob", MINTED_SEED, groups=["dfe-viewers"])

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False

    def test_an_org_scoped_admin_does_not_count(self, tmp_path: Path, crud):
        """Org-scoped roles bind inside that org, so its members cannot run the deployment."""
        store, groups = self._stores(tmp_path, crud)
        groups.create("acme-admins", roles=["admin"], members=["carol"], scope="org:acme")
        store.create("carol", MINTED_SEED, groups=["acme-admins"])

        assert admin_retirement.another_admin_exists(store, groups, "admin", bindings={}) is False


# -- Deployment hints -----------------------------------------


class TestDeploymentHints:
    def test_injected_target_wins_over_detection(self):
        assert detect_deploy_kind("kubernetes") == KUBERNETES
        assert detect_deploy_kind("docker") == DOCKER

    def test_unknown_target_falls_back_to_runtime_detection(self):
        assert detect_deploy_kind("unknown") in (DOCKER, KUBERNETES, LOCAL)

    def test_kubernetes_command_names_the_namespace_secret_and_key(self):
        command = credential_fetch_command(
            KUBERNETES, namespace="dfe", secret_name="dfe-engine", secret_key="admin-password"
        )
        assert command == (
            "kubectl -n dfe get secret dfe-engine -o jsonpath='{.data.admin-password}' | base64 -d"
        )

    def test_docker_and_local_commands(self):
        assert credential_fetch_command(DOCKER) == "make creds"
        assert "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD" in credential_fetch_command(LOCAL)

    @pytest.mark.parametrize(
        ("deployer_command", "expected"),
        [
            # A published compose install has no checkout, so it names its own way.
            ("log in with the first-login password", "log in with the first-login password"),
            # A checkout names none, and blank is the same as unset.
            ("", "make creds"),
            ("   ", "make creds"),
        ],
    )
    def test_a_docker_deployer_s_own_command_wins(self, deployer_command, expected):
        assert credential_fetch_command(DOCKER, deployer_command=deployer_command) == expected

    def test_rotation_command_is_a_store_operation(self):
        assert "patch secret" in rotation_store_command(
            KUBERNETES, namespace="dfe", secret_name="dfe-engine", secret_key="admin-password"
        )
        assert "env/engine.env, then: make up" in rotation_store_command(DOCKER)

    @pytest.mark.parametrize(
        ("deployer_command", "expected"),
        [
            # A published compose install has no checkout, so it names its own way.
            (
                "re-run the install with DFE_ADMIN_PASSWORD set",
                "re-run the install with DFE_ADMIN_PASSWORD set",
            ),
            # A checkout names none, and blank is the same as unset.
            ("", "set DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD in env/engine.env, then: make up"),
            ("   ", "set DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD in env/engine.env, then: make up"),
        ],
    )
    def test_a_docker_deployer_s_own_rotation_command_wins(self, deployer_command, expected):
        assert rotation_store_command(DOCKER, deployer_command=deployer_command) == expected
