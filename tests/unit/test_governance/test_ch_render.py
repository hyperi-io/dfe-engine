#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_ch_render.py
#  Purpose:      Pure CH-RBAC DDL rendering + config model unit tests (no cluster)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Unit tests for the pure config -> ClickHouse DDL rendering (spec section 7)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dfe_engine.governance.ch.models import (
    ChServiceRole,
    ChTier,
    GroupChBinding,
    default_service_roles,
    default_tiers,
    org_user_name,
    tenant_policy_name,
)
from dfe_engine.governance.ch.reconciler import resolve_grant_databases
from dfe_engine.governance.ch.render import (
    ReplacingGrant,
    render_materialise,
    render_pinned_user,
    render_service_role,
    render_service_user,
    render_tenant_axis,
    render_tier,
)


def _joined(stmts: list[str]) -> str:
    return "\n".join(stmts)


class TestNaming:
    def test_tier_object_names(self):
        t = ChTier(name="analyst_tier_2", kind="analyst")
        assert t.role() == "dfe_analyst_tier_2_role"
        assert t.profile() == "dfe_analyst_tier_2_profile"
        assert t.quota_name() == "dfe_analyst_tier_2_quota"

    def test_tenant_names(self):
        assert org_user_name("acme") == "dfe_org_acme"
        assert tenant_policy_name("dfe", "events") == "dfe_rowpol_tenant_dfe_events"

    def test_group_user_default_and_override(self):
        assert GroupChBinding(group="soc-ro").user() == "dfe_grp_soc-ro"
        assert GroupChBinding(group="x", ch_user="custom").user() == "custom"


class TestCatalogueNaming:
    """Every name the engine mints comes from the catalogue's naming rules, never a literal."""

    @pytest.fixture
    def renamed(self, monkeypatch):
        from dfe_engine.governance.ch import models

        real = models.catalogue()
        naming = {
            **real["naming"],
            "role": "x_{name}_r",
            "service_user": "svc_{name}",
        }
        monkeypatch.setattr(models, "catalogue", lambda: {**real, "naming": naming})

    def test_the_service_user_and_role_follow_the_catalogue(self, renamed):
        role = ChServiceRole(name="loader", mint_user=True)
        assert role.user() == "svc_loader"
        assert role.role() == "x_loader_r"

    def test_the_roles_a_group_is_granted_follow_the_catalogue(self, renamed):
        from dfe_engine.governance.ch.reconciler import ChRbacReconciler

        tier = ChTier(name="t1", kind="analyst", default=True)
        extra = ChServiceRole(name="otel_reader")
        stmts = ChRbacReconciler(admin_client=None).render_all(
            tiers=[tier],
            service_roles=[extra],
            orgs=[],
            bindings=[GroupChBinding(group="soc", ch_roles=["otel_reader"])],
            org_tables=[],
            service_hashes={},
            group_hashes={"soc": "sochash"},
            org_hashes={},
        )
        assert "GRANT `x_t1_r`, `x_otel_reader_r` TO `dfe_grp_soc` WITH REPLACE OPTION" in _joined(
            stmts
        )

    def test_a_tier_naming_no_quota_interval_takes_the_catalogues(self, monkeypatch):
        from dfe_engine.governance.ch import models

        real = models.catalogue()
        tiers = [{**t, "quota": {**t["quota"], "interval": "30 minute"}} for t in real["tiers"]]
        monkeypatch.setattr(models, "catalogue", lambda: {**real, "tiers": tiers})
        assert ChTier(name="mine").quota_interval() == "30 minute"
        assert ChTier(name="mine", quota={"interval": "1 day"}).quota_interval() == "1 day"


class TestRenderTier:
    def test_analyst_tier_full(self):
        t = ChTier(
            name="analyst_tier_2",
            kind="analyst",
            grants=["SELECT ON dfe.*"],
            settings={"readonly": 1, "max_memory_usage": 4294967296, "max_execution_time": 300},
            quota={"interval": "1 hour", "queries": 1000, "errors": 100},
        )
        stmts = render_tier(t)
        s = _joined(stmts)
        # the role comes first. The profile then precedes the ALTER that carries it
        assert stmts[0] == "CREATE ROLE IF NOT EXISTS `dfe_analyst_tier_2_role`"
        assert stmts[1] == ("CREATE SETTINGS PROFILE IF NOT EXISTS `dfe_analyst_tier_2_profile`")
        # the ALTER carries the settings so edits reach an existing profile
        assert "ALTER SETTINGS PROFILE `dfe_analyst_tier_2_profile` SETTINGS" in stmts[2]
        assert "readonly = 1" in stmts[2]
        assert "interval = " not in s  # interval is not a per-interval maximum
        assert "CREATE ROLE IF NOT EXISTS `dfe_analyst_tier_2_role`" in s
        assert "GRANT SELECT ON dfe.* TO `dfe_analyst_tier_2_role` WITH REPLACE OPTION" in s
        assert (
            "ALTER ROLE `dfe_analyst_tier_2_role` SETTINGS PROFILE `dfe_analyst_tier_2_profile`"
            in s
        )

    @pytest.mark.parametrize(
        ("kind", "quotas"),
        [
            (
                "analyst",
                [
                    "`dfe_t_client_key_quota` KEYED BY client_key, user_name {limits} "
                    "TO `dfe_t_client_key_role`",
                    "`dfe_t_quota` KEYED BY user_name {limits} "
                    "TO `dfe_t_role` EXCEPT `dfe_t_client_key_role`",
                ],
            ),
            ("hunt", ["`dfe_t_quota` KEYED BY client_key, user_name {limits} TO `dfe_t_role`"]),
        ],
    )
    def test_each_quota_counts_its_own_users(self, kind, quotas):
        quota = {"interval": "1 hour", "queries": 1000, "errors": 100}
        stmts = render_tier(ChTier(name="t", kind=kind, quota=quota))
        limits = "FOR INTERVAL 1 hour MAX errors = 100, queries = 1000"
        want = [
            f"{verb} {quota.format(limits=limits)}"
            for quota in quotas
            for verb in ("CREATE QUOTA IF NOT EXISTS", "ALTER QUOTA")
        ]
        assert [s for s in stmts if " QUOTA " in s] == want

    def test_tier_without_quota_or_settings(self):
        stmts = render_tier(ChTier(name="bare", grants=["SELECT ON dfe.*"]))
        s = _joined(stmts)
        assert "CREATE SETTINGS PROFILE" not in s
        assert "CREATE QUOTA" not in s
        assert "ALTER ROLE" not in s
        assert "CREATE ROLE IF NOT EXISTS `dfe_bare_role`" in s

    def test_role_precedes_the_quota_assigned_to_it(self):
        """ClickHouse rejects a quota naming a role that does not exist yet.

        The failure is UNKNOWN_ROLE at reconcile time, and only on a cluster where
        the role was not already present - so a cluster that has run before hides
        it. Membership assertions cannot catch an ordering fault. This can.
        """
        stmts = render_tier(ChTier(name="t", quota={"interval": "1 hour", "queries": 1}))
        role_at = max(i for i, s in enumerate(stmts) if s.startswith("CREATE ROLE"))
        quota_at = next(i for i, s in enumerate(stmts) if s.startswith("CREATE QUOTA"))
        assert role_at < quota_at

    @pytest.mark.parametrize(
        ("grants", "expected"),
        [
            pytest.param(
                ["SELECT ON dfe.*", "SELECT ON system.parts"],
                "GRANT SELECT ON dfe.*, SELECT ON system.parts TO `dfe_t_role` WITH REPLACE OPTION",
                id="every-grant-in-one-replacing-statement",
            ),
            pytest.param([], "REVOKE ALL ON *.* FROM `dfe_t_role`", id="no-grants-revokes-all"),
        ],
    )
    def test_the_grants_replace_what_the_role_holds(self, grants, expected):
        stmts = render_tier(ChTier(name="t", grants=grants))
        assert [s for s in stmts if "GRANT" in s or "REVOKE" in s] == [expected]

    def test_a_refused_replacing_grant_falls_back_to_revoke_then_each_grant(self):
        grant = next(
            s
            for s in render_tier(ChTier(name="t", grants=["SELECT ON dfe.*", "BAD ON x"]))
            if isinstance(s, ReplacingGrant)
        )
        assert grant.fallback() == [
            "REVOKE ALL ON *.* FROM `dfe_t_role`",
            "GRANT SELECT ON dfe.* TO `dfe_t_role`",
            "GRANT BAD ON x TO `dfe_t_role`",
        ]

    def test_quota_maxima_excludes_interval(self):
        t = ChTier(name="x", quota={"interval": "1 day", "queries": 5})
        assert t.quota_maxima() == {"queries": 5}
        assert t.quota_interval() == "1 day"


class TestRenderServiceRole:
    def test_loader(self):
        r = ChServiceRole(
            name="loader",
            mint_user=True,
            grants=["INSERT ON dfe.*"],
            settings={"async_insert": 1},
        )
        s = _joined(render_service_role(r))
        assert "CREATE SETTINGS PROFILE IF NOT EXISTS `dfe_loader_profile`" in s
        assert "CREATE ROLE IF NOT EXISTS `dfe_loader_role`" in s
        assert "GRANT INSERT ON dfe.* TO `dfe_loader_role` WITH REPLACE OPTION" in s
        # the minted user is not rendered here (secret-bearing, reconciler's job)
        assert "CREATE USER" not in s
        assert r.user() == "dfe_loader"


class TestRenderServiceUser:
    def test_password_is_reasserted_via_alter(self):
        """Same convergence as the pinned user: the minted service user's password
        is re-asserted every reconcile so it can never drift from its stored
        ch/service/<name> secret (the value /hyperdx/connection serves)."""
        r = ChServiceRole(name="query_reader", mint_user=True, grants=["SELECT ON dfe.*"])
        s = _joined(render_service_user(r, "cafef00d"))
        assert (
            "CREATE USER IF NOT EXISTS `dfe_query_reader` "
            "IDENTIFIED WITH sha256_hash BY 'cafef00d'" in s
        )
        assert "ALTER USER `dfe_query_reader` IDENTIFIED WITH sha256_hash BY 'cafef00d'" in s
        assert "GRANT `dfe_query_reader_role` TO `dfe_query_reader`" in s


class TestRenderTenantAxis:
    def test_shared_role_and_getsetting_policy(self):
        s = _joined(render_tenant_axis([("dfe", "events")]))
        assert "CREATE ROLE IF NOT EXISTS `dfe_tenant_role`" in s
        assert (
            "AS RESTRICTIVE FOR SELECT USING "
            "has(splitByChar(',', getSetting('SQL_current_tenant_id')), _org_id)" in s
        )
        assert "`dfe_rowpol_tenant_dfe_events` ON `dfe`.`events`" in s
        assert "PERMISSIVE" not in s  # HARD CONSTRAINT: restrictive-only

    def test_policy_per_table(self):
        stmts = render_tenant_axis([("dfe", "events"), ("dfe_hunts", "results")])
        s = _joined(stmts)
        assert s.count("CREATE ROW POLICY") == 2
        assert "`dfe_hunts`.`results`" in s

    def test_no_tables_just_role_and_its_system_grants(self):
        assert render_tenant_axis([]) == [
            "CREATE ROLE IF NOT EXISTS `dfe_tenant_role`",
            "GRANT SELECT ON system.columns, SELECT ON system.merge_tree_settings, "
            "SELECT ON system.settings, SELECT ON system.shared_merge_tree_settings, "
            "SELECT ON system.table_engines, SELECT ON system.tables "
            "TO `dfe_tenant_role` WITH REPLACE OPTION",
        ]

    def test_tenant_gets_no_operational_system_tables(self):
        """A tenant reads schema metadata, never the deployment or query history."""
        s = _joined(render_tenant_axis([]))
        for table in ("query_log", "processes", "clusters", "disks", "parts", "users"):
            assert f"system.{table} TO" not in s

    def test_no_per_org_objects(self):
        """The whole point of the shared axis: org count never changes it."""
        s = _joined(render_tenant_axis([("dfe", "events")]))
        assert "acme" not in s

    def test_deny_tables_get_a_using_0_policy(self):
        """A tenant-reachable table with no _org_id is denied, not read in full."""
        s = _joined(render_tenant_axis([("dfe", "events")], [("dfe", "hunt_lease")]))
        # the _org_id table keeps its has() predicate
        assert "`dfe_rowpol_tenant_dfe_events` ON `dfe`.`events`" in s
        assert "getSetting('SQL_current_tenant_id')" in s
        # the non-_org_id table is default-deny for the tenant role
        assert (
            "CREATE ROW POLICY IF NOT EXISTS `dfe_rowpol_tenant_dfe_hunt_lease` "
            "ON `dfe`.`hunt_lease` AS RESTRICTIVE FOR SELECT USING 0 "
            "TO `dfe_tenant_role`" in s
        )
        assert "PERMISSIVE" not in s  # restrictive-only, both kinds

    def test_each_filter_is_reasserted_in_place_and_nothing_is_dropped(self):
        # A table moving between the two kinds keeps its policy's name, so only an
        # ALTER changes the filter. A DROP first would leave it open to every org.
        stmts = render_tenant_axis([("dfe", "events")], [("dfe", "hunt_lease")])

        assert (
            "ALTER ROW POLICY `dfe_rowpol_tenant_dfe_events` ON `dfe`.`events` "
            "AS RESTRICTIVE FOR SELECT USING "
            "has(splitByChar(',', getSetting('SQL_current_tenant_id')), _org_id) "
            "TO `dfe_tenant_role`"
        ) in stmts
        assert (
            "ALTER ROW POLICY `dfe_rowpol_tenant_dfe_hunt_lease` ON `dfe`.`hunt_lease` "
            "AS RESTRICTIVE FOR SELECT USING 0 TO `dfe_tenant_role`"
        ) in stmts
        assert not [s for s in stmts if s.startswith("DROP")]

    def test_deny_tables_default_empty_changes_nothing(self):
        """No deny list -> only the _org_id policy, no USING 0."""
        assert _joined(render_tenant_axis([("dfe", "events")])).count("USING 0") == 0

    def test_deny_policy_covers_an_otel_shaped_table(self):
        """The deny backstop fences dfe.otel_* (no _org_id). Under D9 the broad
        dfe.* grant DOES reach it, so this USING 0 policy is the SOLE control
        keeping otel/meta tables away from a fenced tenant user."""
        s = _joined(render_tenant_axis([("dfe", "default")], [("dfe", "otel_logs")]))
        assert (
            "CREATE ROW POLICY IF NOT EXISTS `dfe_rowpol_tenant_dfe_otel_logs` "
            "ON `dfe`.`otel_logs` AS RESTRICTIVE FOR SELECT USING 0 "
            "TO `dfe_tenant_role`" in s
        )


class TestRenderPinnedUser:
    def test_org_tied_user_pins_and_holds_the_tenant_role(self):
        s = _joined(
            render_pinned_user(
                "dfe_org_acme", "abc123", tier_role="dfe_analyst_tier_2_role", org_ids=["acme"]
            )
        )
        assert (
            "CREATE USER IF NOT EXISTS `dfe_org_acme` IDENTIFIED WITH sha256_hash BY 'abc123'" in s
        )
        assert (
            "GRANT `dfe_analyst_tier_2_role`, `dfe_tenant_role` TO `dfe_org_acme` "
            "WITH REPLACE OPTION" in s
        )
        # READONLY is the enforcement: an attacker SETTINGS override is a 452.
        assert "ALTER USER `dfe_org_acme` SETTINGS SQL_current_tenant_id = 'acme' READONLY" in s

    def test_extra_roles_compose_onto_the_tier(self):
        s = _joined(
            render_pinned_user(
                "dfe_grp_admins",
                "h",
                tier_role="dfe_t_role",
                org_ids=[],
                extra_roles=["dfe_otel_reader_role"],
            )
        )
        # One replacing grant, so a role dropped from the binding is revoked.
        assert (
            "GRANT `dfe_t_role`, `dfe_otel_reader_role` TO `dfe_grp_admins` WITH REPLACE OPTION"
            in s
        )
        assert s.count("GRANT ") == 1

    def test_the_grant_waits_on_the_pin(self):
        *_, pin, grant = render_pinned_user("dfe_org_acme", "x", tier_role="r", org_ids=["acme"])
        assert pin.startswith("ALTER USER `dfe_org_acme` SETTINGS ")
        assert pin in getattr(grant, "after", ())

    @pytest.mark.parametrize(
        ("org_ids", "pin"),
        [(["acme"], "SQL_current_tenant_id = 'acme' READONLY, "), ([], "")],
        ids=["pinned", "unpinned"],
    )
    def test_the_settings_hold_the_query_log_at_the_servers_values(self, org_ids, pin):
        stmts = render_pinned_user("u", "h", tier_role="r", org_ids=org_ids)
        assert [s for s in stmts if " SETTINGS " in s] == [
            f"ALTER USER `u` SETTINGS {pin}log_queries CONST, log_queries_cut_to_length CONST, "
            "log_queries_min_query_duration_ms CONST, log_queries_min_type CONST, "
            "log_queries_probability CONST"
        ]

    def test_lifting_a_pin_waits_on_the_grant(self):
        *_, grant, settings = render_pinned_user("u", "h", tier_role="r", org_ids=[])
        assert grant == "GRANT `r` TO `u` WITH REPLACE OPTION"
        assert grant in getattr(settings, "after", ())

    def test_multi_org_ids_join_into_one_pin(self):
        s = _joined(
            render_pinned_user("dfe_org_x", "h", tier_role="dfe_t_role", org_ids=["a", "b"])
        )
        assert "SETTINGS SQL_current_tenant_id = 'a,b' READONLY" in s

    def test_unrestricted_user_gets_no_pin_and_no_tenant_role(self):
        s = _joined(render_pinned_user("dfe_grp_admin", "h", tier_role="dfe_t_role", org_ids=[]))
        assert "GRANT `dfe_t_role`" in s
        assert "dfe_tenant_role" not in s
        assert "SQL_current_tenant_id" not in s

    def test_org_and_platform_users_differ_only_by_the_tenant_pin(self):
        """D9: no per-user data-grant difference. Both org and platform users hold
        the analyst tier role (which carries the broad dfe.* grant), so a fenced org
        user sees every source table automatically. render_pinned_user never emits a
        direct dfe.* grant on either user - isolation is the tenant role + row
        policy, not grant scope. Only the org user gets the tenant role + pin."""
        org = _joined(
            render_pinned_user(
                "dfe_org_acme", "h", tier_role="dfe_analyst_tier_2_role", org_ids=["acme"]
            )
        )
        platform = _joined(
            render_pinned_user("dfe_grp_ops", "h", tier_role="dfe_analyst_tier_2_role", org_ids=[])
        )
        # both get the tier role. Neither gets a direct whole-db data grant
        assert "GRANT `dfe_analyst_tier_2_role`, `dfe_tenant_role` TO `dfe_org_acme`" in org
        assert "GRANT `dfe_analyst_tier_2_role` TO `dfe_grp_ops` WITH REPLACE OPTION" in platform
        assert "GRANT SELECT ON dfe.*" not in org
        assert "GRANT SELECT ON dfe.*" not in platform
        # only the org user is fenced by the tenant role + READONLY pin
        assert "SQL_current_tenant_id = 'acme' READONLY" in org
        assert "dfe_tenant_role" not in platform
        assert "SQL_current_tenant_id" not in platform

    def test_pin_escaping(self):
        s = _joined(
            render_pinned_user("dfe_org_x", "h", tier_role="dfe_t_role", org_ids=["o'brien"])
        )
        assert "SQL_current_tenant_id = 'o''brien'" in s

    def test_comma_in_org_id_is_rejected(self):
        """A comma would split into fragments that match nothing - refuse it."""
        with pytest.raises(ValueError):
            render_pinned_user("dfe_org_x", "h", tier_role="dfe_t_role", org_ids=["a,b"])

    def test_empty_org_id_is_rejected(self):
        # An empty id would pin '' and match every row whose _org_id defaulted to empty.
        with pytest.raises(ValueError):
            render_pinned_user(
                org_ids=["", "acme"], pw_hash="h", tier_role="dfe_t_role", user="dfe_org_x"
            )

    def test_password_is_reasserted_via_alter(self):
        """Regression: CREATE USER IF NOT EXISTS sets a password only at first
        create, so an existing user keeps a stale hash while the stored secret
        rotated (CH auth 516). An ALTER must re-assert the hash every reconcile."""
        s = _joined(
            render_pinned_user(
                "dfe_org_acme", "deadbeef", tier_role="dfe_analyst_tier_2_role", org_ids=["acme"]
            )
        )
        assert "ALTER USER `dfe_org_acme` IDENTIFIED WITH sha256_hash BY 'deadbeef'" in s


class TestDefaultTiers:
    def test_six_tiers_two_families(self):
        assert {t.name for t in default_tiers()} == {
            "analyst_tier_1",
            "analyst_tier_2",
            "analyst_tier_3",
            "hunt_tier_1",
            "hunt_tier_2",
            "hunt_tier_3",
        }

    def test_one_default_per_kind(self):
        assert {t.kind: t.name for t in default_tiers() if t.default} == {
            "analyst": "analyst_tier_2",
            "hunt": "hunt_tier_2",
        }

    @pytest.mark.parametrize(
        ("tier", "setting", "rendered"),
        [
            ("analyst_tier_1", "max_memory_usage", "17179869184 MIN 1 MAX 17179869184"),
            ("analyst_tier_1", "max_execution_time", "600 MIN 1 MAX 600"),
            # HyperDX sends max_execution_time=60 on every query, so no time cap sits below it.
            ("analyst_tier_3", "max_execution_time", "2 MIN 1 MAX 60"),
            ("hunt_tier_2", "max_execution_time", "120 MIN 1 MAX 120"),
            ("hunt_tier_3", "max_memory_usage", "1073741824 MIN 1 MAX 1073741824"),
            # HyperDX's key queries send max_rows_to_read=0, so it stays a plain value.
            ("analyst_tier_2", "max_rows_to_read", "0"),
        ],
    )
    def test_locked_memory_and_timeouts(self, tier, setting, rendered):
        by_name = {t.name: t for t in default_tiers()}
        assert f"{setting} = {rendered}" in _joined(render_tier(by_name[tier]))

    def test_analyst_readonly_hunt_not(self):
        by_name = {t.name: t for t in default_tiers()}
        assert by_name["analyst_tier_2"].settings.get("readonly") == 2
        assert "readonly" not in by_name["hunt_tier_2"].settings

    def test_hunt_has_insert_grant_analyst_not(self):
        by_name = {t.name: t for t in default_tiers()}
        assert any("INSERT" in g for g in by_name["hunt_tier_1"].grants)
        assert all("INSERT" not in g for g in by_name["analyst_tier_1"].grants)

    def test_analyst_tier_grants_the_whole_data_db(self):
        """D9: the analyst tier role grants the broad dfe.* for every user, so a new
        source table is visible automatically with no admin action. Isolation is by
        row policy, not by narrowing the grant to dfe.main."""
        by_name = {t.name: t for t in resolve_grant_databases(default_tiers(), "dfe")}
        for n in ("analyst_tier_1", "analyst_tier_2", "analyst_tier_3"):
            grants = by_name[n].grants
            assert "SELECT ON dfe.*" in grants
            assert "SELECT ON dfe.main" not in grants

    def test_seeded_grants_name_no_database(self):
        """The seeds carry the {db} placeholder, never a database name.

        A literal here would silently ignore a deployment that renames its data
        database and grant on one it does not have.
        """
        for tier in default_tiers():
            for grant in tier.grants:
                assert "dfe" not in grant

    def test_resolution_targets_the_configured_database(self):
        """A renamed data database reaches the grants."""
        by_name = {t.name: t for t in resolve_grant_databases(default_tiers(), "acme")}
        assert "SELECT ON acme.*" in by_name["analyst_tier_2"].grants

    def test_a_constraint_outside_its_bounds_is_refused_at_edit_time(self):
        with pytest.raises(ValueError, match="outside"):
            ChTier(name="t", settings={"max_execution_time": {"value": 90, "min": 1, "max": 60}})

    def test_every_default_tier_renders_profile_role_quota(self):
        for t in default_tiers():
            s = _joined(render_tier(t))
            assert f"CREATE ROLE IF NOT EXISTS `dfe_{t.name}_role`" in s
            assert f"CREATE SETTINGS PROFILE IF NOT EXISTS `dfe_{t.name}_profile`" in s
            assert f"CREATE QUOTA IF NOT EXISTS `dfe_{t.name}_quota`" in s


class TestDefaultServiceRoles:
    def test_seeded_service_roles(self):
        assert {r.name for r in default_service_roles()} == {
            "loader",
            "query_reader",
            "hunt_runner",
            "otel_writer",
            "otel_reader",
        }

    def test_mint_user_flags(self):
        by_name = {r.name: r for r in default_service_roles()}
        assert by_name["loader"].mint_user is True
        assert by_name["query_reader"].mint_user is True
        assert by_name["otel_writer"].mint_user is True
        # otel_reader is composed onto group users, never a minted user of its own.
        # hunt_runner's flag is the dfe-schemas catalogue's, and moves with its version.
        assert by_name["otel_reader"].mint_user is False

    def test_otel_writer_writes_the_otel_tables_alone(self):
        """The collector's user: a table-prefix grant, so it can write no data table."""
        roles = resolve_grant_databases(default_service_roles(), "dfe")
        writer = {r.name: r for r in roles}["otel_writer"]
        assert [g for g in writer.grants if g.startswith("INSERT")] == ["INSERT ON dfe.otel_*"]
        assert "SELECT ON dfe.*" not in writer.grants

    def test_otel_reader_reads_the_otel_database(self):
        # The otel tables live in the one DFE database, and the read is db-wide.
        roles = resolve_grant_databases(default_service_roles(), "dfe")
        otel = {r.name: r for r in roles}["otel_reader"]
        assert otel.grants == ["SELECT ON dfe.*"]
        # regression: never the old literal `otel` database (which never existed)
        assert otel.grants != ["SELECT ON otel.*"]

    def test_query_reader_readonly_no_ddl_select_only(self):
        qr = {r.name: r for r in default_service_roles()}["query_reader"]
        # readonly=2, not 1: hyperdx sends per-query output settings and readonly=1
        # rejects them (code 164). allow_ddl=0 + SELECT-only keep it read-only.
        assert qr.settings["readonly"] == 2
        assert qr.settings["allow_ddl"] == 0
        assert all("INSERT" not in g for g in qr.grants)

    def test_query_reader_reads_the_whole_data_db_including_otel(self):
        """The platform reader keeps whole-db read of dfe - dfe.otel_* included.
        It holds no tenant role, so the deny row policies never target it."""
        roles = resolve_grant_databases(default_service_roles(), "dfe")
        qr = {r.name: r for r in roles}["query_reader"]
        assert "SELECT ON dfe.*" in qr.grants

    def test_query_reader_reads_the_clickhouse_system_tables(self):
        """The platform reader backs the pre-canned ClickHouse dashboards.

        Those tiles are raw SQL over ``system``, so without these grants every
        one of them returns ACCESS_DENIED.
        """
        qr = {r.name: r for r in default_service_roles()}["query_reader"]

        for table in ("query_log", "metric_log", "asynchronous_metric_log", "parts"):
            assert f"SELECT ON system.{table}" in qr.grants
        # Named one by one: a blanket `system.*` would also hand over every
        # future system table.
        assert "SELECT ON system.*" not in qr.grants

    def test_no_analyst_tier_reaches_the_system_database(self):
        """A tenant's own CH user must not read ClickHouse's internals."""
        for tier in default_tiers():
            assert all("system." not in grant for grant in tier.grants)

    def test_loader_inserts_and_async(self):
        loader = {r.name: r for r in default_service_roles()}["loader"]
        assert any("INSERT" in g for g in loader.grants)
        assert loader.settings["async_insert"] == 1

    def test_service_roles_render_a_role_each(self):
        for r in default_service_roles():
            s = _joined(render_service_role(r))
            assert f"CREATE ROLE IF NOT EXISTS `dfe_{r.name}_role`" in s


class TestRenderMaterialise:
    def test_projects_without_creating_anything(self):
        """The two tables are manifest objects. The reconciler only writes rows."""
        s = _joined(render_materialise([], []))
        assert "CREATE" not in s
        # nothing configured: every row is removed, and the table is never emptied first
        assert "TRUNCATE" not in s
        assert "ALTER TABLE dfe_meta.orgs DELETE WHERE 1" in s
        assert "ALTER TABLE dfe_meta.ch_tiers DELETE WHERE 1" in s

    def test_a_run_stopped_after_any_statement_leaves_the_rows_it_started_with(self):
        """Inserts first and removals last: no prefix of the run empties a table."""
        org = SimpleNamespace(name="acme", org_ids=["acme"], display_name="", enabled=True)
        tier = ChTier(name="analyst_tier_2", kind="analyst", default=True)
        stmts = render_materialise([org], [tier])

        assert [s.split(" (")[0] for s in stmts[:2]] == [
            "INSERT INTO dfe_meta.orgs",
            "INSERT INTO dfe_meta.ch_tiers",
        ]
        assert stmts[2:] == [
            "ALTER TABLE dfe_meta.orgs DELETE WHERE name NOT IN ('acme')",
            "ALTER TABLE dfe_meta.ch_tiers DELETE WHERE name NOT IN ('analyst_tier_2')",
        ]

    def test_inserts_orgs_and_tiers(self):
        org = SimpleNamespace(
            name="acme", org_ids=["acme", "acme2"], display_name="Acme", enabled=True
        )
        tier = ChTier(name="analyst_tier_2", kind="analyst", default=True)
        s = _joined(render_materialise([org], [tier]))
        assert (
            "INSERT INTO dfe_meta.orgs (name, org_ids, display_name, enabled) VALUES "
            "('acme', ['acme', 'acme2'], 'Acme', 1)" in s
        )
        assert (
            "INSERT INTO dfe_meta.ch_tiers (name, kind, is_default) VALUES "
            "('analyst_tier_2', 'analyst', 1)" in s
        )

    def test_disabled_org_and_empty_ids(self):
        org = SimpleNamespace(name="x", org_ids=[], display_name="", enabled=False)
        s = _joined(render_materialise([org], []))
        assert "VALUES ('x', [], '', 0)" in s
