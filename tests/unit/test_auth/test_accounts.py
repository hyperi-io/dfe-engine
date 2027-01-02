#  Project:      dfe-engine
#  File:         tests/unit/test_auth/test_accounts.py
#  Purpose:      Tests for YAML-backed AccountStore
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import bcrypt
import pytest

from dfe_engine.auth import accounts as accounts_module
from dfe_engine.auth.accounts import (
    Account,
    AccountExistsError,
    AccountFileError,
    AccountStore,
    LinkedIdentity,
    discard_created,
    soft_delete_account,
)
from dfe_engine.auth.identity_links import unlink_provider
from dfe_engine.delete_marks import SavedObjectsLeftError
from tests.support.present import present

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    """AccountStore backed by a temporary directory."""
    store = AccountStore(tmp_path / "accounts")
    # As the app gives it one, so a deleted name can be used again.
    store.clear_saved = lambda _scope, _scope_id: None
    return store


# ---------------------------------------------------------------------------
# Account.create
# ---------------------------------------------------------------------------


class TestCreate:
    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_create_leaves_a_file_it_cannot_read(self, store, tmp_path):
        store.create("alice", "A-long-enough-passphrase-1")
        path = tmp_path / "accounts" / "alice.yaml"
        before = path.read_text()
        path.chmod(0o200)
        try:
            with pytest.raises(AccountExistsError):
                store.create("alice", "Another-long-passphrase-2")
            with pytest.raises(AccountFileError):
                store.get("alice")
        finally:
            path.chmod(0o600)
        assert path.read_text() == before

    def test_a_delete_keeps_what_an_unloadable_account_is_signed_in_as(self, store, tmp_path):
        cleared: list[str] = []
        store.create("bob", "A-long-enough-passphrase-1")
        (tmp_path / "accounts" / "broken.yaml").write_text("subject: bob\nenabled: [1]\n")
        store.clear_saved = lambda _scope, scope_id: cleared.append(scope_id)

        store.delete("bob")
        store.finish_delete("bob")

        assert cleared == []

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_a_delete_stays_marked_while_an_account_file_cannot_be_read(self, store, tmp_path):
        cleared: list[str] = []
        store.create("bob", "A-long-enough-passphrase-1")
        broken = tmp_path / "accounts" / "broken.yaml"
        broken.write_text("subject: bob\n")
        broken.chmod(0o000)
        store.clear_saved = lambda _scope, scope_id: cleared.append(scope_id)
        try:
            store.delete("bob")
            with pytest.raises(SavedObjectsLeftError):
                store.finish_delete("bob")
        finally:
            broken.chmod(0o600)

        assert cleared == []
        assert (tmp_path / "accounts" / ".deleting" / "bob").exists()

    def test_create_returns_account(self, store):
        account = store.create("alice", "password123")
        assert isinstance(account, Account)
        assert account.username == "alice"

    def test_create_hashes_password(self, store):
        store.create("alice", "password123")
        account = store.get("alice")
        assert account is not None
        assert account.password_hash.startswith("$2b$")
        assert account.password_hash != "password123"

    def test_create_default_enabled(self, store):
        account = store.create("alice", "password123")
        assert account.enabled is True

    def test_create_empty_groups_by_default(self, store):
        account = store.create("alice", "password123")
        assert account.groups == []

    def test_create_with_groups(self, store):
        account = store.create("alice", "password123", groups=["admins", "ops"])
        assert account.groups == ["admins", "ops"]

    def test_create_with_contact_fields(self, store):
        account = store.create(
            "alice",
            "password123",
            email="alice@example.com",
            phone="+15551212",
            name="Alice Example",
        )
        assert account.email == "alice@example.com"
        assert account.phone == "+15551212"
        assert account.name == "Alice Example"
        got = store.get("alice")
        assert got is not None
        assert got.email == "alice@example.com"
        assert got.phone == "+15551212"
        assert got.name == "Alice Example"

    def test_create_defaults_contact_fields_empty(self, store):
        account = store.create("alice", "password123")
        assert account.email == ""
        assert account.phone == ""
        assert account.name == ""

    @pytest.mark.parametrize(
        ("first", "second"),
        [("alice", "alice"), ("alice", "Alice"), ("Alice", "ALICE"), ("Bob.Smith", "bob.smith")],
    )
    def test_create_duplicate_raises(self, store, first, second):
        store.create(first, "password123")
        with pytest.raises(AccountExistsError, match=first):
            store.create(second, "other-password")
        assert [a.username for a in store.list()] == [first]

    def test_create_rejects_unsafe_name(self, store):
        # Username becomes the {username}.yaml filename stem - path traversal /
        # separators / a trailing newline must be rejected so an account cannot
        # be written outside the store dir or with a malformed name.
        for bad in ("../evil", "a/b", "..", ".hidden", "with space", "bad\n", ""):
            with pytest.raises(ValueError, match="Invalid account name"):
                store.create(bad, "password123")

    def test_create_sets_timestamps(self, store):
        account = store.create("alice", "password123")
        assert account.created_at != ""
        assert account.updated_at != ""

    def test_create_writes_yaml_file(self, store, tmp_path):
        store.create("alice", "password123")
        yaml_file = tmp_path / "accounts" / "alice.yaml"
        assert yaml_file.exists()

    def test_create_username_not_in_yaml(self, store, tmp_path):
        """Username is the filename stem -- NOT stored inside the YAML.

        ``previous_username`` is a different field and may appear empty. The
        identity key itself must not.
        """
        store.create("alice", "password123")
        yaml_file = tmp_path / "accounts" / "alice.yaml"
        content = yaml_file.read_text()
        assert "alice" not in content
        assert "\nusername:" not in f"\n{content}"
        assert not content.startswith("username:")

    def test_create_creates_dir_if_not_exists(self, tmp_path):
        nested = tmp_path / "deep" / "nested" / "accounts"
        store = AccountStore(nested)
        store.create("bob", "pass")
        assert (nested / "bob.yaml").exists()

    def test_a_refused_create_leaves_the_stored_account_as_it_was(self, store, tmp_path):
        store.create("alice", "password123")
        before = (tmp_path / "accounts" / "alice.yaml").read_bytes()

        with pytest.raises(ValueError, match="Account already exists: alice"):
            store.create("alice", "other-password")

        assert (tmp_path / "accounts" / "alice.yaml").read_bytes() == before
        assert list((tmp_path / "accounts").iterdir()) == [tmp_path / "accounts" / "alice.yaml"]


class TestReplicasCreatingOneAccountAtOnce:
    """Replicas share one accounts directory, and each holds its own store."""

    REPLICAS = 8

    def test_exactly_one_create_succeeds_and_its_account_is_the_one_stored(self, tmp_path):
        replicas = [AccountStore(tmp_path / "accounts") for _ in range(self.REPLICAS)]
        barrier = threading.Barrier(self.REPLICAS)

        def create(index: int) -> str | None:
            password = f"password-{index}"
            barrier.wait(timeout=10)
            try:
                replicas[index].create("alice", password)
            except ValueError:
                return None
            return password

        with ThreadPoolExecutor(max_workers=self.REPLICAS) as pool:
            created = [p for p in pool.map(create, range(self.REPLICAS)) if p is not None]

        assert len(created) == 1, created
        assert replicas[0].verify_password("alice", created[0])


# ---------------------------------------------------------------------------
# AccountStore.get
# ---------------------------------------------------------------------------


class TestGet:
    def test_get_existing_returns_account(self, store):
        store.create("alice", "password123")
        account = store.get("alice")
        assert account is not None
        assert account.username == "alice"

    def test_get_nonexistent_returns_none(self, store):
        result = store.get("nobody")
        assert result is None

    @pytest.mark.parametrize("name", ["../accounts/alice", "./alice"])
    def test_get_by_a_name_no_account_can_have_misses(self, store, name):
        """A session subject reaches this lookup, so it never resolves a path onto an account."""
        store.create("alice", "password123")
        assert store.get(name) is None

    def test_get_username_from_filename_not_yaml(self, store):
        """Username must come from the filename stem, not YAML content."""
        store.create("alice", "password123")
        account = store.get("alice")
        assert account.username == "alice"

    def test_get_preserves_groups(self, store):
        store.create("alice", "password123", groups=["ops", "dev"])
        account = store.get("alice")
        assert account.groups == ["ops", "dev"]

    def test_get_legacy_yaml_without_contact_fields(self, store, tmp_path):
        yaml_file = tmp_path / "accounts" / "legacy.yaml"
        yaml_file.write_text(
            "password_hash: '!'\n"
            "enabled: true\n"
            "groups: []\n"
            "external: false\n"
            "source_provider: ''\n"
            "external_id: ''\n"
            "last_login_at: ''\n"
            "created_at: '2026-01-01T00:00:00+00:00'\n"
            "updated_at: '2026-01-01T00:00:00+00:00'\n"
            "attributes: {}\n"
        )
        account = store.get("legacy")
        assert account is not None
        assert account.email == ""
        assert account.phone == ""
        assert account.name == ""
        assert account.blocked is False
        assert account.disabled_at == ""
        assert account.blocked_at == ""


class TestANameThatIsAPath:
    """Every lookup joins the name onto the store directory, so every one refuses a path."""

    OUTSIDE = "../elsewhere/outside"

    @pytest.fixture
    def outside(self, tmp_path):
        """An account file one directory over, where :attr:`OUTSIDE` resolves from the store."""
        AccountStore(tmp_path / "elsewhere").create("outside", "password123")
        return tmp_path / "elsewhere" / "outside.yaml"

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(lambda s, n: s.update(n, enabled=False), id="update"),
            pytest.param(lambda s, n: s.reset_password(n, "another-pw"), id="reset_password"),
            pytest.param(lambda s, n: s.set_attributes(n, {"k": "v"}), id="set_attributes"),
            pytest.param(lambda s, n: s.delete(n), id="delete"),
        ],
    )
    def test_a_change_raises_and_leaves_the_file(self, store, outside, change):
        before = outside.read_bytes()

        with pytest.raises(KeyError):
            change(store, self.OUTSIDE)

        assert outside.read_bytes() == before

    def test_a_password_checked_against_it_never_matches(self, store, outside):
        assert store.verify_password(self.OUTSIDE, "password123") is False


class TestANameThatDiffersOnlyInCase:
    """A case-blind filesystem opens bob.yaml for Bob, which would make Bob's session bob's."""

    def test_it_finds_nothing(self, store, tmp_path):
        store.create("bob", "password123", phone="+61 2 5550 0001")
        if not (tmp_path / "accounts" / "BOB.yaml").exists():
            pytest.skip("this filesystem tells names apart by case")

        assert store.get("Bob") is None
        with pytest.raises(KeyError):
            store.update("Bob", phone="+61 2 5550 9999")
        assert store.get("bob").phone == "+61 2 5550 0001"

    def test_the_probe_answers_for_a_directory_whose_name_has_no_letters(self, tmp_path):
        """2024 swapcases to itself, so the directory's own name cannot be the probe."""
        directory = tmp_path / "2024"
        directory.mkdir()
        (directory / "Case.yaml").write_text("", encoding="utf-8")
        folds_case = (directory / "CASE.yaml").exists()
        (directory / "Case.yaml").unlink()

        assert accounts_module._ignores_case(directory) is folds_case
        assert list(directory.iterdir()) == []

    def test_a_store_in_such_a_directory_finds_nothing_under_another_case(self, tmp_path):
        store = AccountStore(tmp_path / "2024")
        store.create("bob", "password123")
        if not (tmp_path / "2024" / "BOB.yaml").exists():
            pytest.skip("this filesystem tells names apart by case")

        assert store.get("Bob") is None


def test_the_stores_annotations_can_be_read():
    """The store defines list(), which a bare list[...] in its signatures would name."""
    assert AccountStore.list.__annotations__["return"] == list[Account]
    assert AccountStore.create.__annotations__["groups"] == list[str] | None


# ---------------------------------------------------------------------------
# AccountStore.list
# ---------------------------------------------------------------------------


_NO_ACCOUNT = ["", "\n", "# alice\n", "null\n", "---\n", "{}\n"]


@pytest.mark.parametrize("content", _NO_ACCOUNT)
def test_one_of_many_creates_takes_over_an_empty_file(store, monkeypatch, content):
    monkeypatch.setattr(accounts_module, "BCRYPT_ROUNDS", 4)
    path = store._dir / "alice.yaml"
    path.write_text(content)
    assert (store.get("alice"), store.list(), store.is_emptied("alice")) == (None, [], True)
    start = threading.Barrier(8)

    def create(number: int) -> str:
        start.wait(timeout=10)
        try:
            return store.create("alice", "password123", name=str(number)).name
        except AccountExistsError:
            return ""

    with ThreadPoolExecutor(8) as pool:
        made = [name for name in pool.map(create, range(8)) if name]

    assert made == [present(store.get("alice")).name]


def _stamp_a_sign_in(store: AccountStore) -> None:
    store.record_sign_in("alice")


def _bind_a_recovery(store: AccountStore) -> None:
    store.bind_recovery("alice", present(store.get("alice")).session_marker(), "ops")


def _change_attributes(store: AccountStore) -> None:
    store.set_attributes("alice", {"theme": "dark"})


@pytest.mark.parametrize("change", [_stamp_a_sign_in, _bind_a_recovery, _change_attributes])
def test_a_password_reset_is_not_undone_by_a_change_in_flight(store, monkeypatch, change):
    store.create("alice", "password123")
    write = store._write
    resets: list[threading.Thread] = []

    def _write_after_a_reset(path, account):
        if not resets:
            reset = threading.Thread(target=store.reset_password, args=("alice", "password456"))
            resets.append(reset)
            reset.start()
            reset.join(1.0)  # held off until this change is written
        write(path, account)

    monkeypatch.setattr(store, "_write", _write_after_a_reset)
    change(store)
    resets[0].join(30)

    assert store.verify_password("alice", "password456")


@pytest.mark.parametrize("content", ["{not: [yaml", "- a list\n", "enabled: maybe\n"])
def test_a_listing_leaves_out_a_file_that_does_not_load_unless_told_to_raise(store, content):
    store.create("alice", "password123")
    (store._dir / "aaa.yaml").write_text(content)

    assert [a.username for a in store.scan()] == ["alice"]
    assert [a.username for a in store.list()] == ["alice"]
    with pytest.raises(AccountFileError):
        list(store.scan(skip_unreadable=False))


class TestList:
    def test_list_empty_returns_empty(self, store):
        assert store.list() == []

    def test_list_single_account(self, store):
        store.create("alice", "password123")
        accounts = store.list()
        assert len(accounts) == 1
        assert accounts[0].username == "alice"

    def test_list_multiple_accounts(self, store):
        store.create("charlie", "pw3")
        store.create("alice", "pw1")
        store.create("bob", "pw2")
        accounts = store.list()
        assert len(accounts) == 3
        usernames = {a.username for a in accounts}
        assert usernames == {"alice", "bob", "charlie"}

    def test_list_returns_account_objects(self, store):
        store.create("alice", "pw")
        for account in store.list():
            assert isinstance(account, Account)

    @pytest.mark.parametrize("read", ["list", "scan"])
    def test_an_account_deleted_mid_read_is_absent_not_an_error(self, store, monkeypatch, read):
        for name in ("alice", "bob", "carol"):
            store.create(name, "pw")
        real_read = AccountStore._read

        def delete_bob_as_it_is_read(self, path):
            if path.stem == "bob":
                path.unlink()
            return real_read(self, path)

        monkeypatch.setattr(AccountStore, "_read", delete_bob_as_it_is_read)

        assert [a.username for a in getattr(store, read)()] == ["alice", "carol"]

    def test_scan_reads_a_file_only_when_the_caller_asks_for_it(self, store, monkeypatch):
        for name in ("alice", "bob", "carol"):
            store.create(name, "pw")
        reads: list[str] = []
        real_read = AccountStore._read
        monkeypatch.setattr(
            AccountStore,
            "_read",
            lambda self, path: reads.append(path.stem) or real_read(self, path),
        )

        first = next(store.scan())

        assert first.username == "alice"
        assert reads == ["alice"]


# ---------------------------------------------------------------------------
# AccountStore.verify_password
# ---------------------------------------------------------------------------


def _cost(digest: bytes | str) -> int:
    """The bcrypt cost a hash was made at (``$2b$<cost>$...``)."""
    text = digest.decode() if isinstance(digest, bytes) else digest
    return int(text.split("$")[2])


@pytest.fixture
def production_bcrypt_cost(monkeypatch):
    """Lift this tree's cost-4 patch, and keep the cost-12 dummy out of every other test."""
    monkeypatch.undo()
    accounts_module._dummy_hash.cache_clear()
    yield
    accounts_module._dummy_hash.cache_clear()


class TestVerifyPassword:
    def test_an_unknown_user_is_checked_at_the_cost_real_hashes_are_made_at(
        self, store, monkeypatch, production_bcrypt_cost
    ):
        """A cheaper check for a name with no account answers faster, naming it free."""
        store.create("alice", "secret123")
        checked: list[bytes] = []
        monkeypatch.setattr(bcrypt, "checkpw", lambda _pw, digest: checked.append(digest) or False)

        store.verify_password("nobody", "secret123")

        assert _cost(checked[0]) == _cost(store.get("alice").password_hash)

    def test_correct_password_returns_true(self, store):
        store.create("alice", "secret123")
        assert store.verify_password("alice", "secret123") is True

    def test_wrong_password_returns_false(self, store):
        store.create("alice", "secret123")
        assert store.verify_password("alice", "wrongpass") is False

    def test_nonexistent_user_returns_false(self, store):
        result = store.verify_password("nobody", "anypass")
        assert result is False

    def test_empty_password_wrong_returns_false(self, store):
        store.create("alice", "secret123")
        assert store.verify_password("alice", "") is False

    def test_verify_after_reset_uses_new_password(self, store):
        store.create("alice", "oldpass")
        store.reset_password("alice", "newpass")
        assert store.verify_password("alice", "newpass") is True
        assert store.verify_password("alice", "oldpass") is False


# ---------------------------------------------------------------------------
# AccountStore.update
# ---------------------------------------------------------------------------


class TestUpdate:
    def test_update_disable_account(self, store):
        store.create("alice", "password123")
        account = store.update("alice", enabled=False)
        assert account.enabled is False
        assert account.disabled_at != ""

    def test_update_enable_account(self, store):
        store.create("alice", "password123")
        store.update("alice", enabled=False)
        account = store.update("alice", enabled=True)
        assert account.enabled is True
        assert account.disabled_at == ""

    def test_reenable_clears_a_stale_disabled_at(self, store):
        store.create("alice", "password123")
        store.update("alice", enabled=False)
        account = store.update(
            "alice",
            enabled=True,
            disabled_at="2026-01-01T00:00:00+00:00",
        )
        assert account.enabled is True
        assert account.disabled_at == ""
        assert store.get("alice").disabled_at == ""

    def test_disable_sets_a_new_timestamp(self, store):
        store.create("alice", "password123")
        first = store.update("alice", enabled=False)
        store.update("alice", enabled=True)
        time.sleep(0.01)
        second = store.update(
            "alice",
            enabled=False,
            disabled_at="2026-01-01T00:00:00+00:00",
        )
        assert second.enabled is False
        assert second.disabled_at != ""
        assert second.disabled_at != "2026-01-01T00:00:00+00:00"
        assert second.disabled_at != first.disabled_at

    def test_update_change_groups(self, store):
        store.create("alice", "password123", groups=["ops"])
        account = store.update("alice", groups=["admins", "dev"])
        assert account.groups == ["admins", "dev"]

    def test_update_contact_fields(self, store):
        store.create("alice", "password123")
        account = store.update(
            "alice",
            email="alice@example.com",
            phone="+1555",
            name="Alice Example",
        )
        assert account.email == "alice@example.com"
        assert account.phone == "+1555"
        assert account.name == "Alice Example"
        got = store.get("alice")
        assert got.email == "alice@example.com"
        assert got.phone == "+1555"
        assert got.name == "Alice Example"

    def test_update_returns_updated_account(self, store):
        store.create("alice", "password123")
        result = store.update("alice", enabled=False)
        assert isinstance(result, Account)
        assert result.enabled is False

    def test_update_persists_to_disk(self, store):
        store.create("alice", "password123")
        store.update("alice", enabled=False, groups=["ops"])
        # Re-read from disk
        account = store.get("alice")
        assert account.enabled is False
        assert account.groups == ["ops"]

    def test_update_nonexistent_raises(self, store):
        with pytest.raises(KeyError, match="nobody"):
            store.update("nobody", enabled=False)

    def test_update_updates_timestamp(self, store):
        store.create("alice", "password123")
        time.sleep(0.01)  # ensure time advances
        updated = store.update("alice", enabled=True)
        # timestamp should be set (not missing)
        assert updated.updated_at != ""

    def test_account_external_fields(self, tmp_path):
        store = AccountStore(tmp_path / "accounts")
        store.create("external-user", "", groups=["viewers"])
        store.update(
            "external-user",
            external=True,
            source_provider="entra",
            last_login_at="2026-04-03T00:00:00Z",
        )
        acct = present(store.get("external-user"))
        assert acct.external is True
        assert acct.source_provider == "entra"
        assert acct.last_login_at == "2026-04-03T00:00:00Z"
        assert acct.blocked is False

    def test_update_blocked_round_trips(self, store):
        store.create("alice", "password123")
        updated = store.update("alice", blocked=True)
        assert updated.blocked is True
        assert updated.blocked_at != ""
        assert store.get("alice").blocked is True
        assert store.get("alice").blocked_at == updated.blocked_at

        cleared = store.update("alice", blocked=False)
        assert cleared.blocked is False
        assert cleared.blocked_at == ""

    def test_unblock_clears_a_stale_blocked_at(self, store):
        store.create("alice", "password123")
        store.update("alice", blocked=True)
        account = store.update(
            "alice",
            blocked=False,
            blocked_at="2026-01-01T00:00:00+00:00",
        )
        assert account.blocked is False
        assert account.blocked_at == ""
        assert store.get("alice").blocked_at == ""

    def test_block_sets_a_new_timestamp(self, store):
        store.create("alice", "password123")
        first = store.update("alice", blocked=True)
        store.update("alice", blocked=False)
        time.sleep(0.01)
        second = store.update(
            "alice",
            blocked=True,
            blocked_at="2026-01-01T00:00:00+00:00",
        )
        assert second.blocked is True
        assert second.blocked_at != ""
        assert second.blocked_at != "2026-01-01T00:00:00+00:00"
        assert second.blocked_at != first.blocked_at


# ---------------------------------------------------------------------------
# AccountStore.reset_password
# ---------------------------------------------------------------------------


class TestLinkRecords:
    def test_a_link_record_lives_under_links_until_it_is_unlinked(self, store, tmp_path):
        accounts = tmp_path / "accounts"
        store.create("00u1", "")
        store.update("00u1", linked_to="kaz")
        linked = (
            sorted(path.name for path in accounts.glob("*.yaml")),
            sorted(path.name for path in (accounts / "links").glob("*.yaml")),
            store.get("00u1").linked_to,
            [account.username for account in store.scan()],
        )
        store.update("00u1", linked_to="")
        freed = (
            sorted(path.name for path in accounts.glob("*.yaml")),
            sorted(path.name for path in (accounts / "links").glob("*.yaml")),
        )
        assert (linked, freed) == (
            ([], ["00u1.yaml"], "kaz", ["00u1"]),
            (["00u1.yaml"], []),
        )

    def test_a_link_records_name_cannot_be_created_again(self, store):
        store.create("00u1", "")
        store.update("00u1", linked_to="kaz")
        with pytest.raises(ValueError, match="Account already exists: 00u1"):
            store.create("00u1", "")

    def test_deleting_a_link_record_removes_its_file(self, store, tmp_path):
        store.create("00u1", "")
        store.update("00u1", linked_to="kaz")
        store.delete("00u1")
        assert (store.get("00u1"), list((tmp_path / "accounts" / "links").iterdir())) == (None, [])


class TestResetPassword:
    def test_new_password_works(self, store):
        store.create("alice", "oldpass")
        store.reset_password("alice", "newpass")
        assert store.verify_password("alice", "newpass") is True

    def test_old_password_fails_after_reset(self, store):
        store.create("alice", "oldpass")
        store.reset_password("alice", "newpass")
        assert store.verify_password("alice", "oldpass") is False

    def test_reset_persists_to_disk(self, store):
        store.create("alice", "oldpass")
        store.reset_password("alice", "newpass")
        # Re-read account
        account = store.get("alice")
        assert bcrypt.checkpw(b"newpass", account.password_hash.encode())

    def test_reset_nonexistent_raises(self, store):
        with pytest.raises(KeyError, match="nobody"):
            store.reset_password("nobody", "newpass")


# ---------------------------------------------------------------------------
# Session marker: what a token carries, and what moves it
# ---------------------------------------------------------------------------


class TestSessionMarker:
    def test_it_is_stable_while_nothing_changes(self, store):
        store.create("alice", "password123")
        store.update("alice", name="Alice", email="alice@example.com")

        assert store.get("alice").session_marker() == store.get("alice").session_marker()
        assert store.get("alice").session_epoch == ""

    def test_a_password_change_moves_it(self, store):
        store.create("alice", "password123")
        before = store.get("alice").session_marker()

        store.reset_password("alice", "another-password")

        assert store.get("alice").session_marker() != before

    def test_ending_the_sessions_moves_it_and_sets_the_epoch(self, store):
        store.create("alice", "password123")
        before = store.get("alice").session_marker()

        ended = store.end_sessions("alice")

        assert ended.session_epoch
        assert store.get("alice").session_marker() != before
        assert store.get("alice") == ended

    @pytest.mark.parametrize(
        ("field", "first", "second"), [("enabled", False, True), ("blocked", True, False)]
    )
    def test_each_change_of_access_moves_it(self, store, field, first, second):
        store.create("alice", "password123")
        markers = [store.get("alice").session_marker()]

        store.update("alice", **{field: first})
        markers.append(store.get("alice").session_marker())
        store.update("alice", **{field: second})
        markers.append(store.get("alice").session_marker())

        assert len(set(markers)) == 3

    def test_restating_the_access_it_has_leaves_it(self, store):
        store.create("alice", "password123")
        before = store.get("alice").session_marker()

        store.update("alice", enabled=True, blocked=False)

        assert store.get("alice").session_marker() == before

    def test_an_account_created_again_under_the_name_has_another(self, store):
        store.create("alice", "password123")
        before = store.get("alice").session_marker()
        store.delete("alice")
        time.sleep(0.001)

        store.create("alice", "password123")

        assert store.get("alice").session_marker() != before

    def test_ending_the_sessions_of_nobody_raises(self, store):
        with pytest.raises(KeyError, match="nobody"):
            store.end_sessions("nobody")


# ---------------------------------------------------------------------------
# AccountStore.delete
# ---------------------------------------------------------------------------


class TestDelete:
    def test_delete_removes_account(self, store):
        store.create("alice", "password123")
        store.delete("alice")
        assert store.get("alice") is None

    def test_delete_removes_file(self, store, tmp_path):
        store.create("alice", "password123")
        yaml_file = tmp_path / "accounts" / "alice.yaml"
        assert yaml_file.exists()
        store.delete("alice")
        assert not yaml_file.exists()

    def test_delete_nonexistent_raises(self, store):
        with pytest.raises(KeyError, match="nobody"):
            store.delete("nobody")

    def test_delete_does_not_affect_other_accounts(self, store):
        store.create("alice", "pw1")
        store.create("bob", "pw2")
        store.delete("alice")
        assert store.get("bob") is not None
        assert len(store.list()) == 1


class TestDiscardCreated:
    """A create that could not finish removes its own account and nothing else."""

    def test_it_removes_the_account_the_create_stored(self, store):
        created = store.create("alice", "password123")

        discard_created(store, created)

        assert store.get("alice") is None

    def test_an_account_stored_under_the_name_since_is_left_alone(self, store):
        created = store.create("alice", "password123")
        store.delete("alice")
        store.create("alice", "another-password")

        discard_created(store, created)

        assert store.verify_password("alice", "another-password")

    def test_an_account_already_gone_is_not_an_error(self, store):
        created = store.create("alice", "password123")
        store.delete("alice")

        discard_created(store, created)

        assert store.get("alice") is None


class TestDeleteAndUnlinkTakeTheAccountLock:
    def test_a_delete_waits_for_a_write_under_way(self, tmp_path, monkeypatch):
        store = AccountStore(tmp_path / "accounts")
        store.create("kim", "Correct-Horse-Battery-9")
        inside, go, real = threading.Event(), threading.Event(), AccountStore._write

        def write(self, path, account):
            inside.set()
            go.wait(10)
            real(self, path, account)

        monkeypatch.setattr(AccountStore, "_write", write)
        writer = threading.Thread(target=store.end_sessions, args=("kim",))
        writer.start()
        assert inside.wait(10)
        deleter = threading.Thread(target=store.delete, args=("kim",))
        deleter.start()
        deleter.join(0.3)
        assert deleter.is_alive()
        go.set()
        writer.join(10)
        deleter.join(10)

        assert store.get("kim") is None

    def test_an_unlink_keeps_a_sign_in_added_since_it_listed_the_accounts(
        self, tmp_path, monkeypatch
    ):
        store = AccountStore(tmp_path / "accounts")
        store.create("kim", "Correct-Horse-Battery-9")
        old = LinkedIdentity(key="old-kim", provider="old", subject="1")
        store.update("kim", identities=[old])
        added = LinkedIdentity(key="new-kim", provider="new", subject="2")
        real = AccountStore.scan

        def scan(self, **kwargs):
            listed = list(real(self, **kwargs))
            store.update("kim", identities=[old, added])
            return listed

        monkeypatch.setattr(AccountStore, "scan", scan)

        assert unlink_provider(provider="old", store=store) == ["kim"]
        assert present(store.get("kim")).identities == [added]

    def test_an_unlink_ends_sessions_in_the_write_that_removes_the_sign_in(
        self, tmp_path, monkeypatch
    ):
        store = AccountStore(tmp_path / "accounts")
        store.create("kim", "Correct-Horse-Battery-9")
        store.update("kim", identities=[LinkedIdentity(key="old-kim", provider="old", subject="1")])
        generation = present(store.get("kim")).session_generation
        written: list[Account] = []
        real = AccountStore._write

        def write(self, path, account):
            written.append(account)
            real(self, path, account)

        monkeypatch.setattr(AccountStore, "_write", write)

        unlink_provider(provider="old", store=store)

        assert [(a.identities, a.session_generation) for a in written] == [([], generation + 1)]


@pytest.mark.parametrize(
    "damage", ["\nenabled: [", "\nenabled: sometimes"], ids=["does not parse", "no account"]
)
@pytest.mark.parametrize(
    ("entry", "subject"),
    [
        ("sub-7@corp", "sub-7@corp"),
        ("o'brien@corp.com", "o'brien@corp.com"),
        ("'o''brien@corp.com'", "o'brien@corp.com"),
        ("zo\u00eb@corp.com", "zo\u00eb@corp.com"),
        ("Jane Citizen\n  of Corp", "Jane Citizen of Corp"),
        (
            '"https://idp.example/a-very-\\\n  long-subject"',
            "https://idp.example/a-very-long-subject",
        ),
    ],
    ids=["plain", "apostrophe", "quoted", "non-ascii", "folded", "continued"],
)
def test_an_account_file_that_does_not_load_keeps_its_subject(tmp_path, damage, entry, subject):
    cleared: list[tuple[str, str]] = []
    store = AccountStore(tmp_path / "accounts")
    store.clear_saved = lambda scope, scope_id: cleared.append((scope, scope_id))
    store.create("kim", "a-long-passphrase")
    store.update("kim", subject="replaced")
    path = tmp_path / "accounts" / "kim.yaml"
    text = path.read_text(encoding="utf-8").replace("enabled: true", "enabled_was: true")
    text = text.replace("subject: replaced", f"subject: {entry}")
    path.write_text(text + damage, encoding="utf-8")

    store.delete("kim")
    store.finish_delete("kim")

    assert cleared == [("user", "kim"), ("user", subject)]


def test_a_soft_delete_that_fails_leaves_no_second_account(store):
    store.create("alice", "password123")
    before = store.get("alice")

    @contextmanager
    def refused():
        raise OSError("read-only")
        yield

    with pytest.raises(OSError, match="read-only"):
        soft_delete_account(store, "alice", around_unlink=refused)

    assert store.list() == [before]
