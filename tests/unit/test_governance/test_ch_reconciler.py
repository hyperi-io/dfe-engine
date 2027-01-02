#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_ch_reconciler.py
#  Purpose:      Pure reconciler tests - render_all composition + stale-drop diff
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Unit tests for the pure parts of ChRbacReconciler (no cluster).

The apply path (execute + discovery against real CH) is covered by the real-CH
integration tests. Here we prove the ordered DDL composition and the stale-object
diff, both of which are pure functions.
"""

import contextlib
import hashlib
import re
from collections.abc import Generator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import OperationalError
from scalo.logger import logger
from scalo.secrets import SecretsManager

from dfe_engine.governance.ch.models import (
    ChServiceRole,
    ChTier,
    GroupChBinding,
    default_tiers,
    hunt_rule_role,
    tenant_policy_name,
    tenant_role,
)
from dfe_engine.governance.ch.reconciler import (
    ChRbacReconciler,
    TenantFenceError,
    TenantSettingRenamedError,
    _default_tier_name,
    _tenant_granted_dbs,
    compute_drops,
    fence_tables,
)
from dfe_engine.secrets import SecretNameHeldError, build_secrets
from dfe_engine.settings import SecretsSettings
from dfe_engine.source import view_converge
from tests.support.racing_stores import RacingSecrets
from tests.unit.test_governance.ch_reconciler_cases import (
    FENCE_TABLES_CASES,
    ORG_TABLES,
    REACHABLE_TABLES,
    FenceTablesCase,
)


def _org(name: str, ids: list[str]) -> SimpleNamespace:
    return SimpleNamespace(name=name, org_ids=ids)


@contextmanager
def captured_logs() -> Generator[list[str]]:
    """Lines scalo's logger emits inside the block, with the fields bound to each."""
    lines: list[str] = []
    sink_id = logger.add(lines.append, level="DEBUG", format="{level} {message} {extra}")
    try:
        yield lines
    finally:
        logger.remove(sink_id)


class _FakeAdminClient:
    """Records executed DDL. Every discovery query returns no rows but the group-user one.

    Enough to exercise the whole ``reconcile`` apply path without a cluster: the
    empty result_rows mean no existing objects to drop, so only the rendered
    create/alter/grant DDL is executed - which is exactly what we assert on.
    ``group_users`` stands in for the ``dfe_grp_*`` users already in ClickHouse, and
    ``meta_tables`` for the projection tables the schema phase made in ``dfe_meta``.
    """

    def __init__(
        self, group_users: list[str] | None = None, meta_tables: list[str] | None = None
    ) -> None:
        self.executed: list[str] = []
        self._group_users = group_users or []
        self._meta_tables = meta_tables or []

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        params = parameters or {}
        if "system.users" in sql and params.get("prefix") == "dfe_grp_":
            return SimpleNamespace(result_rows=[(name,) for name in self._group_users])
        if "system.tables" in sql and params.get("db") == "dfe_meta":
            wanted = set(params.get("names", []))
            return SimpleNamespace(
                result_rows=[(name,) for name in self._meta_tables if name in wanted]
            )
        return SimpleNamespace(result_rows=[])

    def command(self, stmt: str) -> None:
        self.executed.append(stmt)


class _UsersClient(_FakeAdminClient):
    """A fake whose users are those created and not dropped."""

    def __init__(self, *users: str) -> None:
        super().__init__()
        self.users = set(users)

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        if "system.users" in sql:
            prefix = (parameters or {}).get("prefix", "dfe_org_")
            return SimpleNamespace(result_rows=[(u,) for u in self.users if u.startswith(prefix)])
        return super().query(sql, parameters)

    def command(self, stmt: str) -> None:
        super().command(stmt)
        if stmt.startswith("CREATE USER"):
            self.users.add(stmt.split("`")[1])
        if stmt.startswith("DROP USER"):
            self.users.discard(stmt.split("`")[1])


class _DiscoveringAdminClient(_FakeAdminClient):
    """Records executed DDL. The fence's discovery finds ``ORG_TABLES`` carrying ``_org_id`` and ``REACHABLE_TABLES`` in the granted database, plus ``extra`` tables in both. ``unreachable`` tables exist where no tenant reads them. ``held`` are the (name, database, table) policies already in ClickHouse. They read ``setting``, which each user in ``pinned`` is pinned to."""

    def __init__(
        self,
        extra: list[tuple[str, str]] | None = None,
        held: list[tuple[str, str, str]] | None = None,
        setting: str = "SQL_current_tenant_id",
        pinned: tuple[str, ...] = (),
        unreachable: list[tuple[str, str]] | None = None,
    ) -> None:
        super().__init__()
        self._unreachable = unreachable or []
        self._setting = setting
        self._pinned = pinned
        self._extra = extra or []
        self._held = held or []

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        """Answer the fence's discovery reads, and every other read as the base client does."""
        if "engine IN" in sql:
            return SimpleNamespace(
                result_rows=[(table,) for _db, table in REACHABLE_TABLES + self._extra]
            )
        if "FROM system.columns" in sql:
            return SimpleNamespace(result_rows=ORG_TABLES + self._extra)
        if "FROM system.tables" in sql:
            tables = REACHABLE_TABLES + self._extra
            dbs = (parameters or {}).get("dbs")
            if dbs is None:
                return SimpleNamespace(result_rows=tables)
            fenced = [(*t, int(t[0] in dbs)) for t in tables]
            return SimpleNamespace(result_rows=fenced + [(*t, 0) for t in self._unreachable])
        if "FROM system.row_policies" in sql:
            using = f"has(splitByChar(',', getSetting('{self._setting}')), _org_id)"
            return SimpleNamespace(
                result_rows=[(*held, [tenant_role()], using) for held in self._held]
            )
        if "FROM system.settings_profile_elements" in sql:
            pinned = self._setting in (parameters or {})["names"]
            return SimpleNamespace(result_rows=[(user,) for user in self._pinned if pinned])
        if "FROM system.users" in sql and "LIKE 'dfe_org_%'" in sql:
            return SimpleNamespace(result_rows=[(user,) for user in self._pinned])
        return super().query(sql=sql, parameters=parameters)


def _rec() -> ChRbacReconciler:
    # render_all is pure - it never touches the client.
    return ChRbacReconciler(admin_client=None)


# -- _hash_for (mint-or-reuse) ---------------------------------------
# Real file-backed store, no mocks. Reuse is required: CREATE USER IF NOT
# EXISTS never rotates an existing password, so a fresh mint on every reconcile
# would leave ClickHouse holding a password the store no longer knows.


class TestHashFor:
    def _store(self, tmp_path):
        return build_secrets(SecretsSettings(provider="file", path=str(tmp_path)))

    def test_mints_and_stores_plaintext_returning_its_hash(self, tmp_path):
        store = self._store(tmp_path)
        rec = ChRbacReconciler(admin_client=None, secrets_store=store)
        digest = rec._hash_for("ch/service/loader")
        # the plaintext is recoverable from the store. The hash is of that plaintext
        plaintext = store.get("ch/service/loader")
        assert digest == hashlib.sha256(plaintext.encode()).hexdigest()

    def test_reuses_existing_secret_across_runs(self, tmp_path):
        store = self._store(tmp_path)
        first = ChRbacReconciler(admin_client=None, secrets_store=store)._hash_for("ch/service/x")
        # a second reconciler (fresh instance, same store) must not rotate
        second = ChRbacReconciler(admin_client=None, secrets_store=store)._hash_for("ch/service/x")
        assert first == second

    def test_honours_a_preexisting_password(self, tmp_path):
        store = self._store(tmp_path)
        store.put("ch/service/loader", "already-set")
        rec = ChRbacReconciler(admin_client=None, secrets_store=store)
        assert rec._hash_for("ch/service/loader") == hashlib.sha256(b"already-set").hexdigest()

    def test_distinct_paths_get_distinct_secrets(self, tmp_path):
        store = self._store(tmp_path)
        rec = ChRbacReconciler(admin_client=None, secrets_store=store)
        assert rec._hash_for("ch/service/a") != rec._hash_for("ch/service/b")

    def test_a_replica_that_loses_the_mint_race_keeps_the_stored_password(self, tmp_path):
        """The mint is create-only, so ClickHouse and the store never hold two passwords."""
        first = ChRbacReconciler(admin_client=None, secrets_store=self._store(tmp_path))
        stored_hash = first._hash_for("ch/groups/soc")
        racing = RacingSecrets(
            SecretsManager.from_config({"cache": {"enabled": False}}),
            provider="file",
            root=str(tmp_path),
            blind_to="ch/groups/soc",
        )

        raced_hash = ChRbacReconciler(admin_client=None, secrets_store=racing)._hash_for(
            "ch/groups/soc"
        )

        assert raced_hash == stored_hash
        stored = self._store(tmp_path).get("ch/groups/soc")
        assert hashlib.sha256(stored.encode()).hexdigest() == stored_hash


# -- password <-> served-secret sync (the bug) -----------------------
# The pinned CH user authenticates with the password whose sha256 hash reconcile
# sets on it. /api/v1/hyperdx/connection serves the plaintext at the SAME secret
# path (ch/orgs/<org> for an org, ch/service/<name> for a service user). These
# assert the two agree AFTER a reconcile - so the hyperdx embed's connect can
# never hit CH auth 516 because CREATE USER IF NOT EXISTS left a stale password.


class TestReconcilePasswordSync:
    def _store(self, tmp_path):
        return build_secrets(SecretsSettings(provider="file", path=str(tmp_path)))

    def _analyst_tiers(self):
        return [
            ChTier(name="analyst_tier_2", kind="analyst", default=True, grants=["SELECT ON dfe.*"])
        ]

    def test_org_user_password_matches_the_served_secret(self, tmp_path):
        store = self._store(tmp_path)
        client = _FakeAdminClient()
        ChRbacReconciler(client, secrets_store=store).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[_org("acme", ["acme"])],
            bindings=[],
        )
        # exactly the plaintext GET /hyperdx/connection reads for org 'acme'
        served = store.get("ch/orgs/acme")
        expected = hashlib.sha256(served.encode()).hexdigest()
        assert (
            f"ALTER USER `dfe_org_acme` IDENTIFIED WITH sha256_hash BY '{expected}'"
            in client.executed
        )

    def test_realigns_a_stale_preexisting_user_to_the_stored_secret(self, tmp_path):
        """The reproduced fault: the secret was rotated in the store while the CH
        user survived from an older epoch. CREATE USER IF NOT EXISTS is a no-op on
        it, so only the ALTER carries the realignment to the served value."""
        store = self._store(tmp_path)
        store.put("ch/orgs/acme", "rotated-pw")
        client = _FakeAdminClient()
        ChRbacReconciler(client, secrets_store=store).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[_org("acme", ["acme"])],
            bindings=[],
        )
        expected = hashlib.sha256(b"rotated-pw").hexdigest()
        assert (
            f"ALTER USER `dfe_org_acme` IDENTIFIED WITH sha256_hash BY '{expected}'"
            in client.executed
        )

    def test_a_reconcile_drops_the_user_of_a_group_that_no_longer_exists(self, tmp_path):
        client = _FakeAdminClient(group_users=["dfe_grp_soc", "dfe_grp_deleted"])
        result = ChRbacReconciler(client, secrets_store=self._store(tmp_path)).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[],
            bindings=[GroupChBinding(group="soc")],
        )
        assert result.dropped == ["DROP USER IF EXISTS `dfe_grp_deleted`"]
        assert "DROP USER IF EXISTS `dfe_grp_deleted`" in client.executed
        assert not any("DROP USER IF EXISTS `dfe_grp_soc`" in s for s in client.executed)

    def test_a_dropped_groups_secret_is_deleted_with_it(self, tmp_path):
        store = self._store(tmp_path)
        store.put("ch/groups/deleted", "old-password")
        client = _FakeAdminClient(group_users=["dfe_grp_soc", "dfe_grp_deleted"])
        result = ChRbacReconciler(client, secrets_store=store).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[],
            bindings=[GroupChBinding(group="soc")],
        )
        assert not store.exists("ch/groups/deleted")
        assert store.exists("ch/groups/soc")
        assert result.forgotten == ["group/deleted"]

    @pytest.mark.parametrize(
        ("error", "stops"),
        [
            pytest.param(RuntimeError("Code: 497. DB::Exception: refused"), False, id="refused"),
            pytest.param(OperationalError("connection reset"), True, id="run-stopped"),
        ],
    )
    @pytest.mark.parametrize(
        ("user", "path"),
        [("dfe_org_gone", "ch/orgs/gone"), ("dfe_grp_gone", "ch/groups/gone")],
    )
    def test_a_user_left_by_its_drop_holds_no_stored_password(
        self, tmp_path, user, path, error, stops
    ):
        class _FailsDrops(_UsersClient):
            failing = True

            def command(self, stmt: str) -> None:
                if self.failing and stmt.startswith("DROP USER"):
                    raise error
                super().command(stmt)

        store = self._store(tmp_path)
        store.put(path, "old-password")
        client = _FailsDrops(user)
        reconciler = ChRbacReconciler(client, secrets_store=store)

        def run():
            return reconciler.reconcile(
                tiers=self._analyst_tiers(), service_roles=[], orgs=[], bindings=[]
            )

        with pytest.raises(OperationalError) if stops else contextlib.nullcontext():
            run()
        assert not store.exists(path)
        assert user in client.users

        client.failing = False
        run()
        assert user not in client.users

    def test_a_group_still_bound_under_another_user_keeps_its_secret(self, tmp_path):
        """Its live user reads the same ``ch/groups/<group>`` secret as the one dropped."""
        store = self._store(tmp_path)
        client = _FakeAdminClient(group_users=["dfe_grp_soc"])
        ChRbacReconciler(client, secrets_store=store).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[],
            bindings=[GroupChBinding(group="soc", ch_user="dfe_grp_custom")],
        )
        assert "DROP USER IF EXISTS `dfe_grp_soc`" in client.executed
        assert store.exists("ch/groups/soc")

    def test_a_secret_that_will_not_delete_is_reported_and_the_run_finishes(self, tmp_path):
        class _StuckStore:
            def __init__(self, inner) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def delete(self, path: str) -> None:
                raise RuntimeError("store is read-only")

        client = _FakeAdminClient(group_users=["dfe_grp_deleted"])
        result = ChRbacReconciler(
            client, secrets_store=_StuckStore(self._store(tmp_path))
        ).reconcile(tiers=self._analyst_tiers(), service_roles=[], orgs=[], bindings=[])
        assert "DROP USER IF EXISTS `dfe_grp_deleted`" in client.executed
        assert result.forgotten == []
        assert result.errors == [
            "deleting the secret of dropped group 'deleted' failed; the engine log has the reason"
        ]

    def test_a_dropped_orgs_secret_is_deleted_and_an_unreadable_orgs_kept(self, tmp_path):
        store = self._store(tmp_path)
        for org in ("gone", "broken"):
            store.put(f"ch/orgs/{org}", "old-password")
        result = ChRbacReconciler(
            _UsersClient("dfe_org_gone", "dfe_org_broken", "dfe_org_acme"), secrets_store=store
        ).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[_org("acme", ["acme"])],
            bindings=[],
            unreadable_orgs=["broken"],
        )
        assert not store.exists("ch/orgs/gone")
        assert store.exists("ch/orgs/broken")
        assert store.exists("ch/orgs/acme")
        assert result.forgotten == ["org/gone"]

    @pytest.mark.parametrize(
        ("user", "path"),
        [("dfe_org_gone", "ch/orgs/gone"), ("dfe_grp_gone", "ch/groups/gone")],
    )
    def test_a_secret_that_did_not_delete_is_deleted_by_the_next_run(self, tmp_path, user, path):
        class _FailsOnce:
            def __init__(self, inner) -> None:
                self._inner, self._failed = inner, False

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def delete(self, path: str) -> None:
                if not self._failed:
                    self._failed = True
                    raise RuntimeError("store is read-only")
                self._inner.delete(path)

        inner = self._store(tmp_path)
        inner.put(path, "old-password")
        client = _UsersClient(user)
        reconciler = ChRbacReconciler(client, secrets_store=_FailsOnce(inner))

        def run():
            return reconciler.reconcile(
                tiers=self._analyst_tiers(), service_roles=[], orgs=[], bindings=[]
            )

        assert run().forgotten == []
        assert inner.exists(path)
        run()
        assert not inner.exists(path)
        assert user not in client.users

    def test_a_held_secret_name_costs_that_org_its_password_and_no_one_else(self, tmp_path):
        """A secrets manager with a recovery window holds a deleted name until it passes."""

        class _Held:
            def __init__(self, inner) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def get_or_none(self, path: str) -> str | None:
                if path == "ch/orgs/back":
                    raise SecretNameHeldError("aws", path, 7)
                return self._inner.get_or_none(path)

        store = self._store(tmp_path)
        store.put("ch/orgs/acme", "kept")
        client = _FakeAdminClient()
        result = ChRbacReconciler(client, secrets_store=_Held(store)).reconcile(
            tiers=self._analyst_tiers(),
            service_roles=[],
            orgs=[_org("back", ["back"]), _org("acme", ["acme"])],
            bindings=[],
        )
        kept = hashlib.sha256(b"kept").hexdigest()
        acme = f"ALTER USER `dfe_org_acme` IDENTIFIED WITH sha256_hash BY '{kept}'"
        assert acme in client.executed
        assert any(s.startswith("ALTER USER `dfe_org_back` IDENTIFIED") for s in client.executed)
        assert "org/back" not in result.minted
        assert result.errors == [
            "the password of org/back was not stored: its deleted secret still holds the name"
        ]

    def test_service_user_password_matches_the_served_secret(self, tmp_path):
        store = self._store(tmp_path)
        client = _FakeAdminClient()
        ChRbacReconciler(client, secrets_store=store).reconcile(
            tiers=[],
            service_roles=[
                ChServiceRole(name="loader", mint_user=True, grants=["INSERT ON dfe.*"])
            ],
            orgs=[],
            bindings=[],
        )
        served = store.get("ch/service/loader")
        expected = hashlib.sha256(served.encode()).hexdigest()
        assert (
            f"ALTER USER `dfe_loader` IDENTIFIED WITH sha256_hash BY '{expected}'"
            in client.executed
        )


class TestProvidedServicePassword:
    """A deployment-provided password wins over mint-or-reuse for its service user.

    A separate pod (the hunt runner) connects with the provided value, so the user
    must carry exactly it, and the store must serve the same value afterwards.
    """

    _RUNNER = ChServiceRole(
        name="hunt_runner", mint_user=True, grants=["SELECT ON dfe.*", "INSERT ON dfe.*"]
    )

    def _store(self, tmp_path):
        return build_secrets(SecretsSettings(provider="file", path=str(tmp_path)))

    def _alter(self, password: str) -> str:
        digest = hashlib.sha256(password.encode()).hexdigest()
        return f"ALTER USER `dfe_hunt_runner` IDENTIFIED WITH sha256_hash BY '{digest}'"

    def test_the_user_takes_the_provided_password_and_the_store_serves_it(self, tmp_path):
        store = self._store(tmp_path)
        client = _FakeAdminClient()
        result = ChRbacReconciler(
            client, secrets_store=store, provided_passwords={"hunt_runner": "given-by-deploy"}
        ).reconcile(tiers=[], service_roles=[self._RUNNER], orgs=[], bindings=[])

        assert self._alter("given-by-deploy") in client.executed
        assert store.get("ch/service/hunt_runner") == "given-by-deploy"
        assert "service/hunt_runner" in result.minted

    def test_a_provided_password_replaces_one_the_engine_minted_earlier(self, tmp_path):
        store = self._store(tmp_path)
        store.put("ch/service/hunt_runner", "minted-last-boot")
        client = _FakeAdminClient()
        ChRbacReconciler(
            client, secrets_store=store, provided_passwords={"hunt_runner": "given-by-deploy"}
        ).reconcile(tiers=[], service_roles=[self._RUNNER], orgs=[], bindings=[])

        assert self._alter("given-by-deploy") in client.executed
        assert self._alter("minted-last-boot") not in client.executed
        assert store.get("ch/service/hunt_runner") == "given-by-deploy"

    def test_a_provided_password_is_not_trimmed(self, tmp_path):
        """The runner reads the same Secret verbatim. One stray byte is an auth failure."""
        client = _FakeAdminClient()
        ChRbacReconciler(
            client,
            secrets_store=self._store(tmp_path),
            provided_passwords={"hunt_runner": " padded\n"},
        ).reconcile(tiers=[], service_roles=[self._RUNNER], orgs=[], bindings=[])

        assert self._alter(" padded\n") in client.executed

    def test_a_provided_password_creates_the_user_without_a_secrets_store(self):
        client = _FakeAdminClient()
        ChRbacReconciler(client, provided_passwords={"hunt_runner": "given-by-deploy"}).reconcile(
            tiers=[], service_roles=[self._RUNNER], orgs=[], bindings=[]
        )

        assert self._alter("given-by-deploy") in client.executed

    def test_without_a_store_or_a_provided_password_no_service_user_is_made(self):
        client = _FakeAdminClient()
        ChRbacReconciler(client).reconcile(
            tiers=[], service_roles=[self._RUNNER], orgs=[], bindings=[]
        )

        assert not any("CREATE USER" in s for s in client.executed)
        assert "CREATE ROLE IF NOT EXISTS `dfe_hunt_runner_role`" in client.executed

    def test_a_role_without_a_provided_password_still_mints_its_own(self, tmp_path):
        store = self._store(tmp_path)
        loader = ChServiceRole(name="loader", mint_user=True, grants=["INSERT ON dfe.*"])
        client = _FakeAdminClient()
        ChRbacReconciler(
            client, secrets_store=store, provided_passwords={"hunt_runner": "given-by-deploy"}
        ).reconcile(tiers=[], service_roles=[self._RUNNER, loader], orgs=[], bindings=[])

        minted = store.get("ch/service/loader")
        assert minted != "given-by-deploy"
        digest = hashlib.sha256(minted.encode()).hexdigest()
        assert f"ALTER USER `dfe_loader` IDENTIFIED WITH sha256_hash BY '{digest}'" in (
            client.executed
        )

    def test_a_provided_password_for_a_role_that_mints_no_user_makes_none(self, tmp_path):
        role = self._RUNNER.model_copy(update={"mint_user": False})
        client = _FakeAdminClient()
        ChRbacReconciler(
            client,
            secrets_store=self._store(tmp_path),
            provided_passwords={"hunt_runner": "given-by-deploy"},
        ).reconcile(tiers=[], service_roles=[role], orgs=[], bindings=[])

        assert not any("CREATE USER" in s for s in client.executed)


class TestReconcileKeepsRulesFenced:
    """What a hunt rule may read stays fenced while tables come and go."""

    _RUNNER = ChServiceRole(name="hunt_runner", mint_user=True, grants=["INSERT ON {db}.*"])

    def _reconcile(self, client: _FakeAdminClient, **provided: str) -> list[str]:
        ChRbacReconciler(client, database="dfe", provided_passwords=provided).reconcile(
            tiers=[], service_roles=[self._RUNNER], orgs=[], bindings=[]
        )
        return client.executed

    def test_a_source_deployed_during_a_run_keeps_its_policy_and_opens_to_rules(self):
        class _Deploying(_DiscoveringAdminClient):
            """A source lands, fenced, as soon as the run has listed the tables."""

            def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
                answer = super().query(sql, parameters)
                if "FROM system.columns" in sql and not self._extra:
                    self._extra = [("dfe", "fresh")]
                    self._held = [(tenant_policy_name("dfe", "fresh"), "dfe", "fresh")]
                    answer = SimpleNamespace(result_rows=ORG_TABLES)
                return answer

        executed = self._reconcile(_Deploying(), hunt_runner="given-by-deploy")

        assert not [stmt for stmt in executed if "DROP ROW POLICY" in stmt]
        replaced = next(i for i, s in enumerate(executed) if "`dfe_hunt_rule_role` WITH REPL" in s)
        opened = "GRANT SELECT ON `dfe`.`fresh` TO `dfe_hunt_rule_role`"
        assert opened in executed[replaced:]

    @pytest.mark.parametrize(
        ("name", "role", "dropped"),
        [
            pytest.param(tenant_policy_name("dfe", "coming"), tenant_role(), False, id="current"),
            pytest.param(tenant_policy_name("dfe", "coming"), "was_tenant", True, id="former-role"),
            pytest.param("dfe_rowpol_acme_dfe_coming", tenant_role(), True, id="per-org"),
        ],
    )
    def test_the_policy_of_a_table_not_made_yet_stays(self, name, role, dropped):
        class _Ahead(_DiscoveringAdminClient):
            def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
                if "FROM system.row_policies" in sql:
                    return SimpleNamespace(result_rows=[(name, "dfe", "coming", [role], "")])
                return super().query(sql, parameters)

        executed = self._reconcile(_Ahead())

        assert (f"DROP ROW POLICY IF EXISTS `{name}` ON `dfe`.`coming`" in executed) is dropped

    def test_a_replica_that_lags_after_the_first_read_drops_no_policy(self):
        """The first list of tables has the table, and each later read answers from a replica without it."""

        class _Behind(_DiscoveringAdminClient):
            listed = False

            def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
                answer = super().query(sql, parameters)
                if "FROM system.columns" in sql or ("FROM system.tables" in sql and self.listed):
                    rows = [row for row in answer.result_rows if tuple(row[:2]) != lagging]
                    return SimpleNamespace(result_rows=rows)
                self.listed = self.listed or "FROM system.tables" in sql
                return answer

        lagging = ORG_TABLES[0]
        name = tenant_policy_name(*lagging)
        client = _Behind(held=[(name, *lagging)])
        ChRbacReconciler(client, database="dfe").reconcile(
            tiers=default_tiers(), service_roles=[], orgs=[], bindings=[]
        )

        about = [
            s for s in client.executed if f"ROW POLICY `{name}`" in s or f"EXISTS `{name}`" in s
        ]
        assert about
        assert not [s for s in about if s.startswith("DROP")]
        assert all("USING 0" in s for s in about)

    @pytest.mark.parametrize("refused", ["", "REVOKE SELECT"], ids=["revoked", "revoke-refused"])
    def test_a_dropped_policy_takes_the_rule_roles_read_with_it(self, refused):
        """No password for the runner this time, so the rule role's grants aren't replaced."""

        class _HasRuleRole(_DiscoveringAdminClient):
            def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
                if "SELECT name FROM system.roles" in sql and "LIKE" not in sql:
                    return SimpleNamespace(result_rows=[("dfe_hunt_rule_role",)])
                return super().query(sql, parameters)

            def command(self, stmt: str) -> None:
                if refused and stmt.startswith(refused):
                    raise RuntimeError("Code: 497. DB::Exception: refused")
                super().command(stmt)

        held = [(tenant_policy_name("dfe", "gone"), "dfe", "gone")]
        executed = self._reconcile(_HasRuleRole(held=held, unreachable=[("dfe", "gone")]))

        about = [stmt.split(" ON ")[0] for stmt in executed if "`dfe`.`gone`" in stmt]
        policy = tenant_policy_name("dfe", "gone")
        both = ["REVOKE SELECT", f"DROP ROW POLICY IF EXISTS `{policy}`"]
        assert about == ([] if refused else both)


class _RenamedAdminClient(_DiscoveringAdminClient):
    """A server whose tenant policies and one org user still name the role ``was_tenant``.

    ``outsider`` adds a user no reconcile renders, who holds only that role. Each policy
    follows the last statement that wrote it, and a statement holding ``refused`` fails.
    """

    def __init__(self, *, outsider: bool = False, refused: str = "") -> None:
        super().__init__()
        self._refused = refused
        self.steps: list[tuple[str, list[tuple[str, str]]]] = []
        self.policies = {
            tenant_policy_name(db, table): (db, table, ["was_tenant"])
            for db, table in REACHABLE_TABLES
        }
        self.holders = {"dfe_org_acme": ["was_tenant"]}
        if outsider:
            self.holders["by_hand"] = ["was_tenant"]

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        if "FROM system.row_policies" in sql:
            rows = [(n, *held, "0") for n, held in self.policies.items()]
            return SimpleNamespace(result_rows=rows)
        if "FROM system.settings_profile_elements" in sql:
            return SimpleNamespace(result_rows=[(user, "'acme'") for user in self.holders])
        if "FROM system.role_grants" in sql:
            rows = [(role, user, None) for user, held in self.holders.items() for role in held]
            return SimpleNamespace(result_rows=rows)
        return super().query(sql, parameters)

    def command(self, stmt: str) -> None:
        if self._refused and self._refused in stmt:
            raise RuntimeError("Code: 497. DB::Exception: refused")
        super().command(stmt)
        names = re.findall(r"`([^`]+)`", stmt)
        if stmt.startswith("ALTER ROW POLICY"):
            policy, db, table, *roles = names
            self.policies[policy] = (db, table, roles)
        elif stmt.startswith("GRANT `") and "WITH REPLACE" in stmt:
            *roles, user = names
            self.holders[user] = roles
        self.steps.append((stmt, self.unfiltered()))

    def unfiltered(self) -> list[tuple[str, str]]:
        """Each (user, table) where the user holds no role the table's policy names."""
        return [
            (user, table)
            for user, held in self.holders.items()
            for _db, table, named in self.policies.values()
            if not set(held) & set(named)
        ]


class TestTenantRoleRename:
    """A renamed tenant role takes over with no org user left unfiltered on the way."""

    @pytest.mark.parametrize(
        ("outsider", "refused", "moved", "retired"),
        [
            pytest.param(False, "", True, True, id="moved"),
            pytest.param(True, "", True, False, id="still-held"),
            pytest.param(False, "ON `dfe`.`main` AS", False, False, id="policy-refused"),
        ],
    )
    def test_no_step_leaves_a_holder_unfiltered(self, tmp_path, outsider, refused, moved, retired):
        client = _RenamedAdminClient(outsider=outsider, refused=refused)

        ChRbacReconciler(
            client,
            secrets_store=build_secrets(SecretsSettings(provider="file", path=str(tmp_path))),
            database="dfe",
        ).reconcile(
            tiers=[ChTier(name="t", kind="analyst", default=True, grants=["SELECT ON {db}.*"])],
            service_roles=[],
            orgs=[_org("acme", ["acme"])],
            bindings=[],
        )

        assert [step for step in client.steps if step[1]] == []
        assert not [stmt for stmt in client.executed if stmt.startswith("DROP USER")]
        granted = ["dfe_t_role", "dfe_tenant_role"] if moved else ["was_tenant"]
        assert client.holders["dfe_org_acme"] == granted
        assert ("DROP ROLE IF EXISTS `was_tenant`" in client.executed) is retired
        named = ["dfe_tenant_role"] if retired else ["dfe_tenant_role", "was_tenant"]
        for _db, table, roles in client.policies.values():
            assert roles == (["was_tenant"] if f"`{table}`" in refused else named), table

    def test_a_deploys_fence_keeps_naming_the_former_role(self):
        client = _RenamedAdminClient()

        fence_tables(client, database="dfe")

        named = [roles for _db, _table, roles in client.policies.values()]
        assert named == [["dfe_tenant_role", "was_tenant"]] * len(REACHABLE_TABLES)
        assert not [stmt for stmt in client.executed if "DROP ROLE" in stmt]


def _full_run(client: _FakeAdminClient) -> list[str]:
    """The errors of a full reconcile that renders no user."""
    reconciler = ChRbacReconciler(client, database="dfe")
    return reconciler.reconcile(tiers=[], service_roles=[], orgs=[], bindings=[]).errors


def _service_run(client: _FakeAdminClient) -> list[str]:
    """The errors of the service-only reconcile, whose runner has a password."""
    runner = ChServiceRole(name="hunt_runner", mint_user=True, grants=["INSERT ON {db}.*"])
    given = {"hunt_runner": "given-by-deploy"}
    reconciler = ChRbacReconciler(client, database="dfe", provided_passwords=given)
    return reconciler.reconcile_service_roles([runner]).errors


def _fence_run(client: _FakeAdminClient) -> list[str]:
    """The refusal a deploy's fence raises, or nothing."""
    try:
        fence_tables(client, database="dfe")
    except TenantFenceError as exc:
        return [str(exc)]
    return []


@pytest.mark.parametrize("run", [_full_run, _service_run, _fence_run])
@pytest.mark.parametrize("pinned", [("dfe_org_acme",), ()], ids=["pinned users", "none pinned"])
def test_a_renamed_tenant_setting_waits_for_the_users_pinned_to_the_old_one(run, pinned):
    """``zeek`` has no policy yet, so it is denied rather than left open while the run is refused.

    No org is registered, so the full run still drops the pinned user as an offboarded one.
    """
    held = [(tenant_policy_name(db, t), db, t) for db, t in ORG_TABLES if t != "zeek"]
    client = _DiscoveringAdminClient(held=held, setting="SQL_former", pinned=pinned)

    errors = run(client)

    altered = [stmt for stmt in client.executed if stmt.startswith("ALTER ROW POLICY")]
    if not pinned:
        assert errors == []
        assert any("SQL_current_tenant_id" in stmt and "`main`" in stmt for stmt in altered)
        return
    assert not [stmt for stmt in client.executed if "getSetting" in stmt]
    drops = ["DROP USER IF EXISTS `dfe_org_acme`"] if run is _full_run else []
    assert [stmt for stmt in client.executed if "USER" in stmt] == drops
    assert [stmt for stmt in altered if "`zeek`" in stmt and "USING 0" in stmt]
    assert not [stmt for stmt in altered if any(f"`{t}`" in stmt for _, _, t in held)]
    (error,) = errors
    assert "SQL_former" in error
    assert "SQL_current_tenant_id" in error


def test_users_still_follow_the_config_while_a_setting_rename_is_refused(tmp_path):
    """The ids go under the setting the policies read, and an org with no user gets none."""
    (analyst,) = [t for t in default_tiers() if t.kind == "analyst" and t.default]

    class _WithRoles(_DiscoveringAdminClient):
        def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
            if sql == "SELECT name FROM system.roles":
                return SimpleNamespace(result_rows=[(analyst.role(),), (tenant_role(),)])
            return super().query(sql, parameters)

    held = [(tenant_policy_name(db, t), db, t) for db, t in ORG_TABLES]
    client = _WithRoles(held=held, setting="SQL_former", pinned=("dfe_org_acme", "dfe_grp_soc"))
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path)))

    result = ChRbacReconciler(client, database="dfe", secrets_store=store).reconcile(
        tiers=[analyst],
        service_roles=[],
        orgs=[_org("acme", ["t-left"]), _org("newco", ["t-new"])],
        bindings=[GroupChBinding(group="soc", org="newco")],
    )

    users = [stmt for stmt in client.executed if "USER" in stmt]
    for user, ids in (("dfe_org_acme", "t-left"), ("dfe_grp_soc", "t-new")):
        pinned = f"ALTER USER `{user}` SETTINGS SQL_former = '{ids}' READONLY, "
        assert [stmt for stmt in users if stmt.startswith(pinned)], users
    assert (
        f"GRANT `{analyst.role()}`, `{tenant_role()}` TO `dfe_org_acme` WITH REPLACE OPTION"
        in client.executed
    )
    assert not [stmt for stmt in client.executed if "newco" in stmt]
    assert not [stmt for stmt in client.executed if "getSetting" in stmt]
    assert any("SQL_former" in error for error in result.errors)


@pytest.mark.parametrize(
    "refused",
    ["GRANT SELECT ON `dfe`.`zeek`", "CREATE ROLE IF NOT EXISTS `dfe_hunt_rule"],
    ids=["the-read", "the-rule-role"],
)
@pytest.mark.parametrize("require_reads", [True, False])
def test_a_hunt_read_not_granted_raises_only_where_reads_are_required(refused, require_reads):
    class _Refuses(_DiscoveringAdminClient):
        def command(self, stmt: str) -> None:
            if stmt.startswith(refused):
                raise RuntimeError("Code: 497. DB::Exception: refused")
            super().command(stmt)

    client = _Refuses()
    with pytest.raises(TenantFenceError) if require_reads else contextlib.nullcontext():
        fence_tables(client, database="dfe", tables=["zeek"], require_reads=require_reads)
    assert any(stmt.startswith("ALTER ROW POLICY") for stmt in client.executed)


@pytest.mark.parametrize("run", [_full_run, _service_run, _fence_run])
def test_a_deny_policy_refused_under_a_renamed_setting_is_said(run):
    class _Refuses(_DiscoveringAdminClient):
        def command(self, stmt: str) -> None:
            if "ROW POLICY" in stmt and "`zeek`" in stmt:
                raise RuntimeError("Code: 497. DB::Exception: refused")
            super().command(stmt)

    client = _Refuses(
        setting="SQL_former",
        pinned=("dfe_org_acme",),
        held=[(tenant_policy_name("dfe", "main"), "dfe", "main")],
    )

    if run is _fence_run:
        with pytest.raises(TenantSettingRenamedError, match="SQL_former"):
            fence_tables(client, database="dfe")
        return
    *denied, refusal = run(client)
    assert denied
    assert all("zeek" in error for error in denied)
    assert "SQL_former" in refusal


@pytest.mark.parametrize(
    "refused",
    ["ON `dfe`.`zeek_ecs` AS", "GRANT SELECT ON `dfe`.`zeek_ecs`", ""],
    ids=["view refused", "read refused", "view fenced"],
)
def test_a_views_refused_policy_leaves_it_unfenced(refused):
    class _Refuses(_DiscoveringAdminClient):
        def command(self, stmt: str) -> None:
            if refused and refused in stmt:
                raise RuntimeError("Code: 497. DB::Exception: refused")
            super().command(stmt)

    client = _Refuses(extra=[("dfe", "zeek_ecs")])
    source: Any = SimpleNamespace(source="zeek", table_name="zeek")

    assert view_converge._fence(client, "dfe", source, ["ecs"]) is not bool(refused)


class TestReconcileServiceRoles:
    """The service-only reconcile that runs when tenant isolation is off."""

    def _store(self, tmp_path):
        return build_secrets(SecretsSettings(provider="file", path=str(tmp_path)))

    def test_it_makes_the_service_users_and_touches_no_tier_org_or_group(self, tmp_path):
        store = self._store(tmp_path)
        client = _FakeAdminClient()
        roles = [
            ChServiceRole(name="hunt_runner", mint_user=True, grants=["SELECT ON {db}.*"]),
            ChServiceRole(name="query_reader", mint_user=True, grants=["SELECT ON {db}.*"]),
            ChServiceRole(name="otel_reader", grants=["SELECT ON {db}.*"]),
        ]
        result = ChRbacReconciler(
            client,
            secrets_store=store,
            database="acme",
            provided_passwords={"hunt_runner": "given-by-deploy"},
        ).reconcile_service_roles(roles)

        executed = "\n".join(client.executed)
        assert "CREATE USER IF NOT EXISTS `dfe_hunt_runner`" in executed
        assert "CREATE USER IF NOT EXISTS `dfe_query_reader`" in executed
        assert "CREATE USER IF NOT EXISTS `dfe_otel_reader`" not in executed
        assert "GRANT SELECT ON acme.* TO `dfe_hunt_runner_role` WITH REPLACE OPTION" in executed
        for absent in ("dfe_org_", "dfe_grp_", "dfe_meta", "TRUNCATE", "DROP", "_tier_"):
            assert absent not in executed
        assert sorted(result.minted) == ["service/hunt_runner", "service/query_reader"]
        assert result.statements == client.executed
        assert result.errors == []

    @pytest.mark.parametrize(
        ("refused", "opened", "granted"),
        [
            pytest.param("none", ["main", "all_sources", "zeek"], True, id="nothing-refused"),
            pytest.param("`dfe`.`zeek` AS", ["main", "all_sources"], True, id="a-policy"),
            pytest.param("DEFAULT ROLE", ["main", "all_sources", "zeek"], False, id="default-role"),
            pytest.param("GRANT `dfe_tenant_role`", [], False, id="the-tenant-role"),
        ],
    )
    def test_a_hunt_rule_gets_only_what_is_fenced(self, tmp_path, refused, opened, granted):
        """Each grant waits on the statements that fence it, and the user's own grant is last."""

        class _Refuses(_DiscoveringAdminClient):
            def command(self, stmt: str) -> None:
                if refused in stmt:
                    raise RuntimeError("Code: 497. DB::Exception: refused")
                super().command(stmt)

        client = _Refuses(held=[(tenant_policy_name("dfe", "main"), "dfe", "main")])
        runner = ChServiceRole(
            name="hunt_runner",
            mint_user=True,
            grants=[
                "SELECT ON {db}.*",
                "INSERT ON {db}.*",
                "SELECT ON system.replicas",
                "SELECT ON intel.*",
                "READ ON REMOTE",
            ],
        )
        ChRbacReconciler(
            client, secrets_store=self._store(tmp_path), database="dfe"
        ).reconcile_service_roles([runner])

        rule = [stmt for stmt in client.executed if stmt.endswith("TO `dfe_hunt_rule_role`")]
        replaced = [stmt for stmt in client.executed if "`dfe_hunt_rule_role` WITH REPLACE" in stmt]
        held_back = refused.startswith("GRANT")
        assert replaced == (
            []
            if held_back
            else [
                "GRANT INSERT ON `dfe`.*, SELECT ON `dfe`.`main` "
                "TO `dfe_hunt_rule_role` WITH REPLACE OPTION"
            ]
        )
        assert [stmt for stmt in rule if "SELECT" in stmt] == [
            f"GRANT SELECT ON `dfe`.`{t}` TO `dfe_hunt_rule_role`" for t in opened if t != "main"
        ]
        last = "GRANT `dfe_hunt_rule_role` TO `dfe_hunt_runner`"
        assert (client.executed[-1] == last) is granted
        assert (last in client.executed) is granted

    def test_a_failing_statement_is_recorded_and_the_rest_still_run(self, tmp_path):
        class _Refuses(_FakeAdminClient):
            def command(self, stmt: str) -> None:
                if stmt.startswith("ALTER SETTINGS PROFILE"):
                    raise RuntimeError("Code: 497. DB::Exception: refused (version 25.8.1.1)")
                super().command(stmt)

        client = _Refuses()
        with captured_logs() as lines:
            result = ChRbacReconciler(
                client, secrets_store=self._store(tmp_path), database="dfe"
            ).reconcile_service_roles(
                [
                    ChServiceRole(
                        name="query_reader",
                        mint_user=True,
                        grants=["SELECT ON {db}.*"],
                        settings={"readonly": 2},
                    )
                ]
            )

        assert len(result.errors) == 1
        assert result.errors[0].startswith("ALTER SETTINGS PROFILE `dfe_query_reader_profile`")
        assert "refused" not in result.errors[0]
        assert any("refused" in line and "ALTER SETTINGS PROFILE" in line for line in lines)
        assert "GRANT `dfe_query_reader_role` TO `dfe_query_reader`" in client.executed

    @pytest.mark.parametrize(
        ("refused", "errors", "granted"),
        [
            pytest.param(
                "WITH REPLACE OPTION",
                1,
                ["SELECT ON dfe.*", "SELECT ON dfe_x.*"],
                id="list-refused",
            ),
            pytest.param("dfe_x", 2, ["SELECT ON dfe.*"], id="one-entry-refused"),
        ],
    )
    def test_a_refused_replacing_grant_leaves_the_role_only_what_clickhouse_took(
        self, tmp_path, refused, errors, granted
    ):
        """The role's old privileges are revoked even when its new list is refused whole."""

        class _Refuses(_FakeAdminClient):
            def command(self, stmt: str) -> None:
                if stmt.startswith("GRANT SELECT") and refused in stmt:
                    raise RuntimeError("Code: 62. DB::Exception: Syntax error")
                super().command(stmt)

        client = _Refuses()
        result = ChRbacReconciler(
            client, secrets_store=self._store(tmp_path), database="dfe"
        ).reconcile_service_roles(
            [ChServiceRole(name="otel_reader", grants=["SELECT ON {db}.*", "SELECT ON dfe_x.*"])]
        )

        role = "`dfe_otel_reader_role`"
        assert len(result.errors) == errors
        after_revoke = client.executed[client.executed.index(f"REVOKE ALL ON *.* FROM {role}") :]
        assert [s for s in after_revoke if s.startswith("GRANT")] == [
            f"GRANT {g} TO {role}" for g in granted
        ]

    def test_a_failing_user_statement_never_reports_its_password_hash(self, tmp_path):
        """``result.errors`` reaches API callers, and a CREATE USER carries the hash."""

        class _RefusesUsers(_FakeAdminClient):
            def command(self, stmt: str) -> None:
                if "IDENTIFIED" in stmt:
                    raise RuntimeError(f"Syntax error near: {stmt}")
                super().command(stmt)

        store = self._store(tmp_path)
        result = ChRbacReconciler(
            _RefusesUsers(), secrets_store=store, database="dfe"
        ).reconcile_service_roles(
            [ChServiceRole(name="query_reader", mint_user=True, grants=["SELECT ON {db}.*"])]
        )

        digest = hashlib.sha256(store.get("ch/service/query_reader").encode()).hexdigest()
        assert result.errors
        assert all("IDENTIFIED" not in error and digest not in error for error in result.errors)

    def test_a_lost_connection_fails_the_run_rather_than_reading_as_partial(self, tmp_path):
        """A partial run is never retried, so an outage recorded as one leaves the users unmade."""

        class _Gone(_FakeAdminClient):
            def command(self, stmt: str) -> None:
                raise ConnectionRefusedError("[Errno 111] Connection refused")

        with pytest.raises(ConnectionRefusedError):
            ChRbacReconciler(
                _Gone(), secrets_store=self._store(tmp_path), database="dfe"
            ).reconcile_service_roles(
                [ChServiceRole(name="hunt_runner", mint_user=True, grants=["SELECT ON {db}.*"])]
            )


class TestGovernanceProjection:
    """The dfe_meta projection is written only once the schema phase has made its tables.

    A write into a missing table fails the same way on every run, and the trigger
    retries any run that left a statement failed, so it would never stand down.
    """

    _TIERS = [
        ChTier(name="analyst_tier_2", kind="analyst", default=True, grants=["SELECT ON dfe.*"])
    ]

    def _reconcile(self, client: _FakeAdminClient):
        return ChRbacReconciler(client).reconcile(
            tiers=self._TIERS, service_roles=[], orgs=[_org("acme", ["acme"])], bindings=[]
        )

    def test_without_the_tables_the_run_applies_everything_else_and_reports_no_error(self):
        client = _FakeAdminClient()
        result = self._reconcile(client)

        assert result.errors == []
        assert not any("dfe_meta" in stmt for stmt in client.executed)
        assert "CREATE ROLE IF NOT EXISTS `dfe_analyst_tier_2_role`" in client.executed
        assert result.projection_missing == ["dfe_meta.ch_tiers", "dfe_meta.orgs"]

    def test_one_missing_table_skips_the_whole_projection(self):
        client = _FakeAdminClient(meta_tables=["orgs"])
        result = self._reconcile(client)

        assert result.errors == []
        assert not any("dfe_meta" in stmt for stmt in client.executed)
        assert result.projection_missing == ["dfe_meta.ch_tiers"]

    def test_with_the_tables_the_projection_is_rewritten(self):
        client = _FakeAdminClient(meta_tables=["orgs", "ch_tiers"])
        result = self._reconcile(client)

        assert result.errors == []
        assert result.projection_missing == []
        assert "TRUNCATE" not in "\n".join(client.executed)
        assert "ALTER TABLE dfe_meta.orgs DELETE WHERE name NOT IN ('acme')" in client.executed
        assert any(stmt.startswith("INSERT INTO dfe_meta.orgs") for stmt in client.executed)
        assert any(stmt.startswith("INSERT INTO dfe_meta.ch_tiers") for stmt in client.executed)

    def test_a_server_that_cannot_be_read_fails_the_run_rather_than_skipping(self):
        """Only absent tables skip the projection, so a lost connection is retried as a failed run."""

        class _LosesTheProjectionCheck(_FakeAdminClient):
            def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
                if "system.tables" in sql and (parameters or {}).get("db") == "dfe_meta":
                    raise OperationalError("HTTPConnectionPool: Connection refused")
                return super().query(sql, parameters)

        client = _LosesTheProjectionCheck()
        with pytest.raises(OperationalError):
            self._reconcile(client)
        assert client.executed == []


class TestDefaultTierName:
    def test_flagged_default_wins(self):
        tiers = [
            ChTier(name="a1", kind="analyst"),
            ChTier(name="a2", kind="analyst", default=True),
        ]
        assert _default_tier_name(tiers, "analyst") == "a2"

    def test_first_of_kind_when_no_default(self):
        tiers = [ChTier(name="a1", kind="analyst"), ChTier(name="a2", kind="analyst")]
        assert _default_tier_name(tiers, "analyst") == "a1"

    def test_empty_when_kind_absent(self):
        assert _default_tier_name([ChTier(name="a1", kind="analyst")], "hunt") == ""


class TestTenantGrantedDbs:
    def test_extracts_db_wide_select_grants_from_analyst_tiers(self):
        tiers = [
            ChTier(
                name="a2",
                kind="analyst",
                grants=["SELECT ON dfe.*", "SELECT ON dfe_hunts.*"],
            ),
            ChTier(name="h2", kind="hunt", grants=["INSERT ON dfe_hunts.*"]),  # not analyst
        ]
        assert _tenant_granted_dbs(tiers) == ["dfe", "dfe_hunts"]

    def test_ignores_non_select_grants(self):
        tiers = [ChTier(name="a", kind="analyst", grants=["INSERT ON dfe.*"])]
        assert _tenant_granted_dbs(tiers) == []

    def test_default_analyst_tiers_discover_dfe(self):
        """The seeded analyst tiers grant broad dfe.* (D9), so dfe stays in the deny
        set, or the tables carrying no _org_id (dfe.otel_*, the engine's own state)
        would get no backstop policy.

        Resolved first: the seeds carry the {db} placeholder, and it is the
        resolved grants the reconciler parses.
        """
        from dfe_engine.governance.ch.models import default_tiers
        from dfe_engine.governance.ch.reconciler import resolve_grant_databases

        assert "dfe" in _tenant_granted_dbs(resolve_grant_databases(default_tiers(), "dfe"))


class TestRenderAll:
    def _inputs(self):
        tiers = [
            ChTier(
                name="analyst_tier_2",
                kind="analyst",
                default=True,
                grants=["SELECT ON dfe.*"],
                settings={"readonly": 1},
            ),
            ChTier(name="hunt_tier_2", kind="hunt", default=True, grants=["INSERT ON dfe_hunts.*"]),
        ]
        service_roles = [ChServiceRole(name="loader", mint_user=True, grants=["INSERT ON dfe.*"])]
        orgs = [_org("acme", ["acme"])]
        bindings = [
            GroupChBinding(group="soc", org="acme"),  # org-scoped, default tier
            GroupChBinding(group="admin"),  # unrestricted, default tier
            GroupChBinding(group="nohash"),  # no minted secret -> skipped
        ]
        return tiers, service_roles, orgs, bindings

    def test_full_composition_and_order(self):
        tiers, service_roles, orgs, bindings = self._inputs()
        stmts = _rec().render_all(
            tiers=tiers,
            service_roles=service_roles,
            orgs=orgs,
            bindings=bindings,
            org_tables=[("dfe", "events")],
            service_hashes={"loader": "svchash"},
            group_hashes={"soc": "sochash", "admin": "adminhash"},  # 'nohash' absent
            org_hashes={"acme": "orghash"},
        )
        s = "\n".join(stmts)
        # ordering: tier role -> tenant axis -> org user -> group user
        assert s.index("dfe_analyst_tier_2_role") < s.index("dfe_tenant_role")
        assert s.index("dfe_rowpol_tenant_dfe_events") < s.index("dfe_org_acme")
        assert s.index("CREATE USER IF NOT EXISTS `dfe_org_acme`") < s.index("dfe_grp_soc")
        # minted service user rendered
        assert "CREATE USER IF NOT EXISTS `dfe_loader`" in s
        assert "GRANT `dfe_loader_role` TO `dfe_loader`" in s
        # the org's pinned user: tier + tenant role + READONLY pin
        assert "GRANT `dfe_analyst_tier_2_role`, `dfe_tenant_role` TO `dfe_org_acme`" in s
        assert "ALTER USER `dfe_org_acme` SETTINGS SQL_current_tenant_id = 'acme' READONLY" in s
        # org-scoped group user: same pinned shape
        assert "GRANT `dfe_analyst_tier_2_role`, `dfe_tenant_role` TO `dfe_grp_soc`" in s
        assert "ALTER USER `dfe_grp_soc` SETTINGS SQL_current_tenant_id = 'acme' READONLY" in s
        # unrestricted user: tier only, no tenant role, no pin
        assert "GRANT `dfe_analyst_tier_2_role` TO `dfe_grp_admin` WITH REPLACE OPTION" in s
        assert "ALTER USER `dfe_grp_admin` SETTINGS SQL_current_tenant_id" not in s
        # binding without a minted secret is skipped
        assert "dfe_grp_nohash" not in s

    def test_row_policy_isolation_end_to_end(self):
        """Full composition with the SEEDED tiers (D9): every user - org and
        platform alike - reads the whole data db via the broad analyst tier role, so
        a fenced org user sees every source table automatically. The org user is
        confined by the tenant role + pin plus the otel deny policy, NOT by a
        narrowed grant."""
        from dfe_engine.governance.ch.models import default_service_roles, default_tiers

        orgs = [_org("acme", ["acme"])]
        bindings = [
            GroupChBinding(group="ops"),  # platform -> tier only, no pin
            GroupChBinding(group="soc", org="acme"),  # org-scoped -> fenced
        ]
        stmts = _rec().render_all(
            tiers=default_tiers(),
            service_roles=default_service_roles(),
            orgs=orgs,
            bindings=bindings,
            org_tables=[("dfe", "default")],
            service_hashes={},
            group_hashes={"ops": "h1", "soc": "h2"},
            org_hashes={"acme": "h3"},
            deny_tables=[("dfe", "otel_logs")],
        )
        s = "\n".join(stmts)
        # the analyst tier role grants the whole data db - an org user reaches every
        # source table through it, never a narrowed dfe.main
        assert "GRANT SELECT ON dfe.* TO `dfe_analyst_tier_2_role`" in s
        assert "GRANT SELECT ON dfe.main TO `dfe_analyst_tier_2_role`" not in s
        # no per-user data grant: org and platform users alike only hold the tier
        # role, never a direct dfe.* grant on the user itself
        assert "GRANT SELECT ON dfe.* TO `dfe_org_acme`" not in s
        assert "GRANT SELECT ON dfe.* TO `dfe_grp_ops`" not in s
        # only the org-scoped users are fenced by the tenant role + pin
        assert "GRANT `dfe_analyst_tier_2_role`, `dfe_tenant_role` TO `dfe_org_acme`" in s
        # a group user alone holds the client key role, since the engine sets its client key
        keyed = "`dfe_analyst_tier_2_role`, `dfe_analyst_tier_2_client_key_role`"
        assert f"GRANT {keyed}, `dfe_tenant_role` TO `dfe_grp_soc`" in s
        assert f"GRANT {keyed} TO `dfe_grp_ops` WITH REPLACE OPTION" in s
        # the deny backstop fences dfe.otel_logs for the tenant role - the sole
        # control keeping otel away from a fenced user now the grant is broad
        assert (
            "`dfe_rowpol_tenant_dfe_otel_logs` ON `dfe`.`otel_logs` "
            "AS RESTRICTIVE FOR SELECT USING 0" in s
        )
        # dfe_query_reader (platform reader) keeps whole-db read incl dfe.otel_*
        reader = [
            x
            for x in s.splitlines()
            if x.endswith("TO `dfe_query_reader_role` WITH REPLACE OPTION")
        ]
        assert len(reader) == 1
        assert reader[0].startswith("GRANT SELECT ON dfe.*, ")

    def test_explicit_tier_overrides_default(self):
        tiers, _service, _orgs, _b = self._inputs()
        b = [GroupChBinding(group="hunter", tier="hunt_tier_2")]
        stmts = _rec().render_all(
            tiers=tiers,
            service_roles=[],
            orgs=[],
            bindings=b,
            org_tables=[],
            service_hashes={},
            group_hashes={"hunter": "h"},
            org_hashes={},
        )
        assert "GRANT `dfe_hunt_tier_2_role` TO `dfe_grp_hunter`" in "\n".join(stmts)

    def test_a_binding_to_an_unlisted_org_renders_nothing(self):
        tiers, _service, _orgs, _b = self._inputs()
        with pytest.raises(KeyError, match="ghost"):
            _rec().render_all(
                tiers=tiers,
                service_roles=[],
                orgs=[],
                bindings=[GroupChBinding(group="x", org="ghost")],
                org_tables=[],
                service_hashes={},
                group_hashes={"x": "h"},
                org_hashes={},
            )

    def test_org_without_minted_secret_gets_no_user(self):
        tiers, _service, _orgs, _b = self._inputs()
        stmts = _rec().render_all(
            tiers=tiers,
            service_roles=[],
            orgs=[_org("acme", ["acme"])],
            bindings=[],
            org_tables=[],
            service_hashes={},
            group_hashes={},
            org_hashes={},  # no secrets store
        )
        assert "dfe_org_acme" not in "\n".join(stmts)

    def test_non_mint_service_role_no_user(self):
        r = [ChServiceRole(name="query_reader", grants=["SELECT ON dfe.*"])]
        stmts = _rec().render_all(
            tiers=[],
            service_roles=r,
            orgs=[],
            bindings=[],
            org_tables=[],
            service_hashes={},
            group_hashes={},
            org_hashes={},
        )
        s = "\n".join(stmts)
        assert "CREATE ROLE IF NOT EXISTS `dfe_query_reader_role`" in s
        assert "CREATE USER" not in s

    def test_deny_tables_render_using_0_policies(self):
        tiers, _service, _orgs, _b = self._inputs()
        stmts = _rec().render_all(
            tiers=tiers,
            service_roles=[],
            orgs=[],
            bindings=[],
            org_tables=[("dfe", "default")],
            service_hashes={},
            group_hashes={},
            org_hashes={},
            deny_tables=[("dfe", "hunt_lease")],
        )
        s = "\n".join(stmts)
        assert "`dfe_rowpol_tenant_dfe_default` ON `dfe`.`default`" in s
        assert (
            "`dfe_rowpol_tenant_dfe_hunt_lease` ON `dfe`.`hunt_lease` "
            "AS RESTRICTIVE FOR SELECT USING 0" in s
        )


class TestComputeDrops:
    def test_old_design_leftovers_swept_policies_first(self):
        """Upgrade path: per-org roles and literal policies all drop."""
        existing_roles = {"dfe_org_acme_role", "dfe_org_gone_role"}
        existing_policies = [
            ("dfe_rowpol_acme_dfe_events", "dfe", "events"),
            ("dfe_rowpol_gone_dfe_events", "dfe", "events"),
        ]
        orgs = [_org("acme", ["acme"])]
        drops = compute_drops(existing_roles, existing_policies, set(), orgs, [("dfe", "events")])
        assert any("DROP ROW POLICY IF EXISTS `dfe_rowpol_acme_dfe_events`" in d for d in drops)
        assert any("DROP ROW POLICY IF EXISTS `dfe_rowpol_gone_dfe_events`" in d for d in drops)
        assert any("DROP ROLE IF EXISTS `dfe_org_acme_role`" in d for d in drops)
        assert any("DROP ROLE IF EXISTS `dfe_org_gone_role`" in d for d in drops)
        # policies drop before roles (a policy targets a role)
        pol_i = next(i for i, d in enumerate(drops) if "ROW POLICY" in d)
        role_i = next(i for i, d in enumerate(drops) if "DROP ROLE" in d)
        assert pol_i < role_i

    def test_no_drops_when_all_desired(self):
        existing_policies = [("dfe_rowpol_tenant_dfe_events", "dfe", "events")]
        existing_users = {"dfe_org_acme"}
        orgs = [_org("acme", ["acme"])]
        assert (
            compute_drops(set(), existing_policies, existing_users, orgs, [("dfe", "events")]) == []
        )

    def test_offboarded_org_user_dropped(self):
        """Deleting the org revokes the credential - the drop IS the offboarding."""
        existing_users = {"dfe_org_acme", "dfe_org_gone"}
        orgs = [_org("acme", ["acme"])]
        drops = compute_drops(set(), [], existing_users, orgs, [])
        assert drops == ["DROP USER IF EXISTS `dfe_org_gone`"]

    def test_ignores_non_dfe_objects(self):
        existing_roles = {"some_other_role", "dfe_org_gone_role"}
        existing_policies = [("handmade_policy", "dfe", "events")]
        existing_users = {"analyst_bob", "dfe_grp_soc"}
        drops = compute_drops(existing_roles, existing_policies, existing_users, [], [])
        assert all("some_other_role" not in d for d in drops)
        assert all("handmade_policy" not in d for d in drops)
        assert all("analyst_bob" not in d for d in drops)
        assert all("dfe_grp_soc" not in d for d in drops)
        assert any("dfe_org_gone_role" in d for d in drops)

    def test_a_deleted_groups_user_is_dropped(self):
        """The group is gone, so its credential - unrestricted for a platform group - goes too."""
        drops = compute_drops(
            set(),
            [],
            set(),
            [],
            [],
            existing_group_users={"dfe_grp_soc", "dfe_grp_gone"},
            bindings=[GroupChBinding(group="soc")],
        )
        assert drops == ["DROP USER IF EXISTS `dfe_grp_gone`"]

    def test_a_group_user_under_its_own_name_is_kept(self):
        drops = compute_drops(
            set(),
            [],
            set(),
            [],
            [],
            existing_group_users={"dfe_grp_custom"},
            bindings=[GroupChBinding(group="soc", ch_user="dfe_grp_custom")],
        )
        assert drops == []

    def test_the_group_sweep_leaves_hand_made_users_alone(self):
        drops = compute_drops(
            set(),
            [],
            set(),
            [],
            [],
            existing_group_users={"analyst_bob", "dfegrp_x"},
            bindings=[],
        )
        assert drops == []

    def test_deny_policies_are_desired_not_dropped(self):
        """A non-_org_id table's deny policy must survive the drop sweep."""
        existing_policies = [
            ("dfe_rowpol_tenant_dfe_default", "dfe", "default"),
            ("dfe_rowpol_tenant_dfe_hunt_lease", "dfe", "hunt_lease"),
        ]
        drops = compute_drops(
            set(),
            existing_policies,
            set(),
            [],
            [("dfe", "default")],
            [("dfe", "hunt_lease")],
        )
        assert drops == []


class TestFenceTables:
    @pytest.mark.parametrize(
        "case", FENCE_TABLES_CASES, ids=[case["id"] for case in FENCE_TABLES_CASES]
    )
    def test_matches_expected(self, case: FenceTablesCase):
        client = _DiscoveringAdminClient()

        applied = fence_tables(admin_client=client, database="dfe", tables=case["tables"])

        policies = [stmt for stmt in client.executed if "ROW POLICY" in stmt]
        assert (applied, policies) == (case["expected_applied"], case["expected_policies"])

    @pytest.mark.parametrize("sources", [0, 200])
    def test_a_deploy_runs_the_same_statements_however_many_tables_exist(self, sources):
        extra = [("dfe", f"source_{i}") for i in range(sources)]
        held = [(tenant_policy_name(db, t), db, t) for db, t in REACHABLE_TABLES + extra]
        client = _DiscoveringAdminClient(extra=extra, held=held)

        applied = fence_tables(client, database="dfe", tables=["zeek"], with_unfenced=True)

        policies = [stmt for stmt in client.executed if "ROW POLICY" in stmt]
        assert applied == 7
        assert len(policies) == 2
        assert all("ON `dfe`.`zeek`" in stmt for stmt in policies)

    @pytest.mark.parametrize(
        ("missing", "using"),
        [("main", "_org_id"), ("hunt_state", "USING 0")],
    )
    def test_a_deploy_fences_a_table_an_earlier_one_left_open(self, missing, using):
        held = [
            (tenant_policy_name(db, t) if t != missing else "dfe_rowpol_handmade", db, t)
            for db, t in REACHABLE_TABLES
        ]
        client = _DiscoveringAdminClient(held=held)

        fence_tables(client, database="dfe", tables=["zeek"], with_unfenced=True)

        fenced = [
            stmt
            for stmt in client.executed
            if "ROW POLICY" in stmt and f"ON `dfe`.`{missing}`" in stmt
        ]
        assert len(fenced) == 2
        assert all(using in stmt for stmt in fenced)

    @pytest.mark.parametrize(
        ("refused", "opened"),
        [
            pytest.param("none", ["all_sources", "main", "zeek"], id="every-policy-applied"),
            pytest.param("`dfe`.`zeek` AS", ["all_sources", "main"], id="one-policy-refused"),
            pytest.param("GRANT `dfe_tenant_role`", [], id="no-tenant-role"),
        ],
    )
    def test_a_table_opens_to_a_hunt_rule_only_once_it_is_fenced(self, refused, opened):
        class _Refuses(_DiscoveringAdminClient):
            def command(self, stmt: str) -> None:
                if refused in stmt:
                    raise RuntimeError("Code: 497. DB::Exception: refused")
                super().command(stmt)

        client = _Refuses()
        raises = pytest.raises(TenantFenceError) if "zeek" in refused else contextlib.nullcontext()
        with raises:
            fence_tables(client, database="dfe")

        grants = [stmt for stmt in client.executed if stmt.startswith("GRANT SELECT ON `dfe`")]
        assert grants == [f"GRANT SELECT ON `dfe`.`{t}` TO `dfe_hunt_rule_role`" for t in opened]

    @pytest.mark.parametrize(
        ("refused", "whole"),
        [("`dfe`.`zeek` AS", False), ("`dfe`.`main` AS", True), ("GRANT", True)],
        ids=["its-own-policy", "another-tables-policy", "a-grant"],
    )
    def test_only_a_refused_policy_of_a_table_asked_for_raises(self, refused, whole):
        class _Refuses(_DiscoveringAdminClient):
            def command(self, stmt: str) -> None:
                if refused in stmt:
                    raise RuntimeError("Code: 497. DB::Exception: refused")
                super().command(stmt)

        client = _Refuses()
        with contextlib.nullcontext() if whole else pytest.raises(TenantFenceError):
            fence_tables(client, database="dfe", tables=["zeek"], with_unfenced=True)

        # What ClickHouse does take is applied either way.
        assert any("ON `dfe`.`hunt_state`" in stmt for stmt in client.executed)

    def test_the_conftest_guard_refuses_a_real_driver_client_and_runs_a_stand_in(self):
        """The source deploy route reaches the fence by name with the manager's own client."""
        from clickhouse_connect.driver.httpclient import HttpClient

        from dfe_engine.governance.ch import reconciler

        # Never connected: the guard decides on the class before the client is used.
        with pytest.raises(RuntimeError, match="conftest guard"):
            reconciler.fence_tables(object.__new__(HttpClient), database="dfe")

        stand_in = _DiscoveringAdminClient()
        assert reconciler.fence_tables(stand_in, database="dfe") > 0
        assert stand_in.executed

    @pytest.mark.parametrize(
        ("table", "ahead", "using"),
        [
            ("fresh", True, "_org_id"),
            ("fresh", False, "USING 0"),
            # One that is there already is fenced as the table it is.
            ("zeek", False, "_org_id"),
        ],
    )
    def test_a_table_about_to_be_made_is_fenced_as_it_will_be(self, table, ahead, using):
        client = _DiscoveringAdminClient()

        fence_tables(client, database="dfe", tables=[table], ahead={table: ahead})

        policies = [stmt for stmt in client.executed if "ROW POLICY" in stmt]
        assert len(policies) == 2
        assert all(f"ON `dfe`.`{table}`" in stmt and using in stmt for stmt in policies)


class _Refusing(_DiscoveringAdminClient):
    """Refuses each statement holding ``refused``. ``pins`` are the ids each tenant user holds."""

    def __init__(
        self, *, refused: str = "", pins: dict[str, str] | None = None, deny: str = "", **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self._refused = refused
        self._pins = pins
        self._deny = deny

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        if self._pins is not None and "SELECT user_name, value" in sql:
            return SimpleNamespace(result_rows=[(u, f"'{v}'") for u, v in self._pins.items()])
        answer = super().query(sql, parameters)
        if self._deny and "FROM system.row_policies" in sql:
            answer.result_rows = [
                (*row[:4], "0" if row[2] == self._deny else row[4]) for row in answer.result_rows
            ]
        return answer

    def command(self, stmt: str) -> None:
        if self._refused and re.search(self._refused, stmt):
            raise RuntimeError("Code: 497. DB::Exception: refused")
        super().command(stmt)


def _reconcile_acme(client: _FakeAdminClient, tmp_path, *, runner: bool = False) -> None:
    (analyst,) = [t for t in default_tiers() if t.kind == "analyst" and t.default]
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path)))
    roles = [ChServiceRole(name="hunt_runner", mint_user=True, grants=["INSERT ON {db}.*"])]
    ChRbacReconciler(client, database="dfe", secrets_store=store).reconcile(
        tiers=[analyst],
        service_roles=roles if runner else [],
        orgs=[_org("acme", ["acme"])],
        bindings=[],
    )


_PIN = r"`dfe_org_acme` SETTINGS SQL_current_tenant_id"
_GRANT = r"TO `dfe_org_acme` WITH REPLACE"


@pytest.mark.parametrize(
    ("refused", "pins", "dropped"),
    [
        pytest.param(_PIN, {}, True, id="pin refused, read every org before"),
        pytest.param(_PIN, {"dfe_org_acme": "other"}, True, id="pin refused, moved org"),
        pytest.param(_PIN, {"dfe_org_acme": "acme"}, False, id="pin refused, held already"),
        pytest.param(_GRANT, {}, True, id="grant refused, read every org before"),
        pytest.param("", {}, False, id="nothing refused"),
    ],
)
def test_a_user_not_held_to_its_orgs_is_dropped_where_its_pin_or_grant_fails(
    tmp_path, refused, pins, dropped
):
    client = _Refusing(refused=refused, pins=pins)

    _reconcile_acme(client, tmp_path)

    assert ("DROP USER IF EXISTS `dfe_org_acme`" in client.executed) is dropped


def test_a_user_is_pinned_under_each_setting_a_live_policy_reads(tmp_path):
    held = [(tenant_policy_name(db, t), db, t) for db, t in ORG_TABLES]
    client = _Refusing(refused=r"ALTER ROW POLICY .*`main`", held=held, setting="SQL_former")

    _reconcile_acme(client, tmp_path)

    (pinned,) = [stmt for stmt in client.executed if " SETTINGS SQL_" in stmt]
    assert "SQL_current_tenant_id = 'acme' READONLY" in pinned
    assert "SQL_former = 'acme' READONLY" in pinned


def test_a_rename_is_seen_in_a_database_the_fence_does_not_reach():
    held = [(tenant_policy_name("elsewhere", "t"), "elsewhere", "t")]
    client = _DiscoveringAdminClient(held=held, setting="SQL_former", pinned=("dfe_org_acme",))

    with pytest.raises(TenantSettingRenamedError, match="SQL_former"):
        fence_tables(client, database="dfe")


@pytest.mark.parametrize("refused", [r"ALTER ROW POLICY .*`main`", ""], ids=["refused", "taken"])
def test_a_hunt_rule_does_not_read_a_table_whose_policy_still_denies(tmp_path, refused):
    held = [(tenant_policy_name(db, t), db, t) for db, t in ORG_TABLES]
    client = _Refusing(refused=refused, held=held, deny="main")

    _reconcile_acme(client, tmp_path, runner=True)

    rule = f"`{hunt_rule_role()}`"
    reads = [s for s in client.executed if "SELECT ON `dfe`.`main`" in s and s.count(rule)]
    assert bool(reads) is (not refused)


@pytest.mark.parametrize("require_reads", [True, False])
def test_a_results_table_still_to_be_made_is_read_where_the_caller_needs_it(require_reads):
    client = _DiscoveringAdminClient()

    fence_tables(
        client,
        database="dfe",
        tables=["later"],
        ahead={"later": True},
        require_reads=require_reads,
    )

    grant = f"GRANT SELECT ON `dfe`.`later` TO `{hunt_rule_role()}`"
    assert (grant in client.executed) is require_reads
