#  Project:      dfe-engine
#  File:         governance/ch/reconciler.py
#  Purpose:      Reconcile the gitops CH-RBAC config into real ClickHouse objects
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""ChRbacReconciler - read the gitops SoT, make ClickHouse match, idempotently.

Rendering is pure (``render_all``). ``reconcile`` adds the I/O: discover the
``_org_id``-bearing tables, mint-or-reuse the per-identity secrets, execute the
DDL, and drop the users of orgs and groups that no longer exist, deleting a
dropped group user's secret with it. Every statement is idempotent (``IF NOT
EXISTS`` / computed diff for drops), so a second run is a no-op.
"""

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from pydantic import BaseModel, Field
from scalo.logger import logger
from scalo.secrets.exceptions import SecretAlreadyExistsError

from dfe_engine.clickhouse.errors import is_connection_error
from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.clickhouse.role_catalogue import CATALOGUE_REF, tenant_setting
from dfe_engine.orgs.tenant_scope import org_tenant_ids
from dfe_engine.schema.require import missing_objects
from dfe_engine.secrets import SecretNameHeldError, mint_value

from .models import (
    HUNT_RUNNER,
    META_ORGS_ID,
    META_TIERS_ID,
    GroupChBinding,
    database_placeholder,
    default_service_roles,
    default_tiers,
    group_of_user,
    group_secret_path,
    group_user_prefix,
    hunt_rule_role,
    meta_projection,
    org_of_user,
    org_secret_path,
    org_user_name,
    role_name,
    tenant_policy_name,
    tenant_role,
)
from .render import (
    ReplacingGrant,
    TenantGrant,
    render_bare_user,
    render_materialise,
    render_pinned_user,
    render_policy_drop,
    render_rule_reads,
    render_rule_role,
    render_service_role,
    render_service_user,
    render_tenant_axis,
    render_tenant_policies,
    render_tier,
)

# Databases whose columns we never scan for _org_id or reconcile against.
_SKIP_DBS = ["system", "information_schema", "INFORMATION_SCHEMA"]

_SETTING_READ = re.compile(r"getSetting\('([^']+)'\)")


class ReconcileResult(BaseModel):
    """What a reconcile run did."""

    statements: list[str] = Field(default_factory=list)  # DDL applied
    dropped: list[str] = Field(default_factory=list)  # stale objects dropped
    minted: list[str] = Field(default_factory=list)  # identities whose secret was touched
    forgotten: list[str] = Field(default_factory=list)  # dropped identities, secret deleted
    errors: list[str] = Field(default_factory=list)
    # Projection tables not on the server, so the projection was left unwritten.
    projection_missing: list[str] = Field(default_factory=list)


def resolve_grant_databases(items: list[Any], database: str) -> list[Any]:
    """Copies of *items* with the ``{db}`` placeholder in their grants resolved.

    The tier and service-role seeds name no database (``models.database_placeholder``), so this is
    what turns them into grants against the deployment's actual one. Copies, so a
    caller's config objects are never mutated and a second reconcile re-resolves
    from the same source.
    """
    placeholder = database_placeholder()
    resolved: list[Any] = []
    for item in items:
        grants = getattr(item, "grants", None)
        if not grants or not any(placeholder in g for g in grants):
            resolved.append(item)
            continue
        resolved.append(
            item.model_copy(update={"grants": [g.replace(placeholder, database) for g in grants]})
        )
    return resolved


def _default_tier_name(tiers: list[Any], kind: str) -> str:
    """Name of the default tier for a kind (the flagged default, else the first)."""
    of_kind = [t for t in tiers if t.kind == kind]
    for t in of_kind:
        if t.default:
            return t.name
    return of_kind[0].name if of_kind else ""


def _tenant_granted_dbs(tiers: list[Any]) -> list[str]:
    """Databases a tenant (pinned) user can SELECT, from the analyst-tier grants.

    Pinned users hold an analyst tier whose grants are ``SELECT ON <db>.*`` (the
    broad data-db grant, D9). A table in one of those dbs that carries no
    ``_org_id`` gets no ``_org_id`` row policy, so the tenant would read it in full
    - this list bounds where that class can hide (``dfe``'s ``otel_*`` etc.) and
    feeds the deny policies rendered by ``render_tenant_axis``.
    """
    dbs: set[str] = set()
    for t in tiers:
        if getattr(t, "kind", "analyst") != "analyst":
            continue
        for grant in getattr(t, "grants", []):
            head, _sep, target = grant.partition(" ON ")
            if head.strip().upper().startswith("SELECT") and target.endswith(".*"):
                dbs.add(target[:-2].strip())
    return sorted(dbs)


def _drop_user(user: str) -> str:
    """The DDL that drops ``user``. Dropping a user takes its grants with it."""
    return f"DROP USER IF EXISTS {quote_identifier(user)}"


def _stale_group_users(existing_group_users: set[str], bindings: list[Any]) -> list[str]:
    """``dfe_grp_*`` users no binding renders any more, sorted."""
    desired = {b.user() for b in bindings}
    return [
        user
        for user in sorted(existing_group_users)
        if user.startswith(group_user_prefix()) and user not in desired
    ]


def _unstored_hash() -> str:
    """The sha256 of a password minted and thrown away, so nothing can sign in with it."""
    return hashlib.sha256(mint_value().encode()).hexdigest()


def _dropped_secrets(
    org_users: set[str],
    kept_orgs: set[str],
    group_users: set[str],
    bindings: list[Any],
) -> list[tuple[str, str, str, str]]:
    """(user, kind, name, secret path) for each dropped user whose secret goes with it.

    An org whose file does not load is in ``kept_orgs``, and a group bound under another
    user name keeps its secret.
    """
    found = [
        (user, "org", org, org_secret_path(org))
        for user in sorted(org_users)
        if (org := org_of_user(user)) is not None and org not in kept_orgs
    ]
    bound = {b.group for b in bindings}
    found += [
        (user, "group", group, group_secret_path(group))
        for user in _stale_group_users(group_users, bindings)
        if (group := group_of_user(user)) is not None and group not in bound
    ]
    return found


def compute_drops(
    existing_org_roles: set[str],
    existing_policies: list[tuple[str, str, str]],
    existing_org_users: set[str],
    orgs: list[Any],
    org_tables: list[tuple[str, str]],
    deny_tables: list[tuple[str, str]] | None = None,
    existing_group_users: set[str] | None = None,
    bindings: list[Any] | None = None,
    rule_role_exists: bool = False,
) -> list[str]:
    """Pure diff: DROP DDL for tenant objects with no config behind them.

    Four sweeps, each prefix-scoped so hand-made CH objects are safe:

    - ``dfe_rowpol_*`` policies not in the desired tenant set. This also retires
      the pre-pinned design's per-org literal policies on upgrade. Where the hunt rule
      role exists, its read of a table left with no tenant policy goes first.
    - ``dfe_org_*`` roles - ALL of them: the pinned design has no per-org roles,
      so any survivor is the old design's leftover.
    - ``dfe_org_*`` users for orgs no longer registered. An offboarded org whose
      credential stays live is still a tenant of the platform. The drop is the
      revocation.
    - ``dfe_grp_*`` users no binding renders any more: the group was deleted or
      renamed, claims no org and holds no platform role, or now claims an org that is
      unregistered or ambiguous. A platform group's user reads every org's rows,
      so leaving it live after the group goes is a credential nothing governs.

    ``existing_policies`` is ``(short_name, db, table)`` from system.row_policies.
    """
    desired_policies = {tenant_policy_name(db, t) for (db, t) in org_tables}
    desired_policies |= {tenant_policy_name(db, t) for (db, t) in (deny_tables or [])}
    desired_users = {org_user_name(o.name) for o in orgs}
    drops: list[str] = []
    for short_name, db, table in existing_policies:
        if short_name.startswith("dfe_rowpol_") and short_name not in desired_policies:
            unfenced = rule_role_exists and (db, table) not in org_tables
            drops += render_policy_drop(short_name, db, table, closes_rule_read=unfenced)
    for role in sorted(existing_org_roles):
        if role.startswith("dfe_org_") and role.endswith("_role"):
            drops.append(f"DROP ROLE IF EXISTS {quote_identifier(role)}")
    for user in sorted(existing_org_users):
        if user.startswith("dfe_org_") and user not in desired_users:
            drops.append(_drop_user(user))
    for user in _stale_group_users(existing_group_users or set(), bindings or []):
        drops.append(_drop_user(user))
    return drops


_STATEMENT_HEAD_CHARS = 60


def _statement_head(stmt: str) -> str:
    """The start of ``stmt``, cut before any ``IDENTIFIED`` clause so no password hash shows."""
    head = stmt.split(" IDENTIFIED ", 1)[0]
    if len(head) <= _STATEMENT_HEAD_CHARS:
        return head
    return f"{head[:_STATEMENT_HEAD_CHARS]}..."


class ChRbacReconciler:
    """Reconcile the gitops CH-RBAC config into real ClickHouse objects.

    ``admin_client`` is a clickhouse-connect client with admin rights (duck-typed:
    ``.command(stmt)`` + ``.query(sql, parameters=...).result_rows``).
    ``secrets_store`` is the scalo.secrets interface (``DfeSecrets``): when absent, tiers
    / roles / org policies still reconcile but no group/org USERS are minted.
    ``database`` is what the ``{db}`` placeholder in the seeded grants resolves to,
    defaulting to the deployment's data database. ``provided_passwords`` maps a
    service role name to the password its deployment supplies, which that minted
    user adopts in place of one the engine mints.
    """

    def __init__(
        self,
        admin_client: Any,
        *,
        secrets_store: Any = None,
        database: str | None = None,
        provided_passwords: Mapping[str, str] | None = None,
    ) -> None:
        self._client = admin_client
        self._secrets = secrets_store
        self._database = database or self._settings_database()
        self._provided = dict(provided_passwords or {})

    @staticmethod
    def _settings_database() -> str:
        """The deployment's data database, or the model default when unloadable."""
        try:
            from dfe_engine.settings import get_settings

            return get_settings().clickhouse.effective_data_database
        except Exception:
            from dfe_engine.settings import ClickHouseSettings

            return str(ClickHouseSettings.model_fields["data_database"].default)

    # ---- discovery -------------------------------------------------------

    def discover_org_id_tables(self, dbs: list[str] | None = None) -> list[tuple[str, str]]:
        """(db, table) for every table carrying an ``_org_id`` column.

        Args:
            dbs: Only the tables in these databases. ``None`` takes every database
                bar the system ones, which is what a full reconcile wants.
        """
        rows = self._client.query(
            "SELECT database, table FROM system.columns "
            "WHERE name = '_org_id' AND database NOT IN {skip:Array(String)} "
            "AND ({scoped:UInt8} = 0 OR database IN {dbs:Array(String)}) "
            "GROUP BY database, table ORDER BY database, table",
            parameters={"skip": _SKIP_DBS, "scoped": int(dbs is not None), "dbs": dbs or []},
        ).result_rows
        return [(r[0], r[1]) for r in rows]

    def discover_tables(self, dbs: list[str]) -> dict[tuple[str, str], bool]:
        """Every (db, table) outside the system databases, and whether tenants need a policy on it.

        That is each table in ``dbs``, the tenant-granted ones, a row policy applies to. It
        leaves out dictionaries, temporaries and each plain view that reads as its caller. A
        view that reads as its definer, or with no check, reads past its table's policy, so
        it needs one of its own, as a materialized view does. The inner table a materialized
        view stores in is a table like any other. The caller deny-policies whichever of
        these carry no ``_org_id``.
        """
        rows = self._client.query(
            "SELECT database, name, database IN {dbs:Array(String)} "
            "AND (engine != 'View' "
            "OR match(create_table_query, 'SQL SECURITY (DEFINER|NONE)')) "
            "AND engine != 'Dictionary' AND is_temporary = 0 "
            "FROM system.tables WHERE database NOT IN {skip:Array(String)} "
            "ORDER BY database, name",
            parameters={"dbs": dbs, "skip": _SKIP_DBS},
        ).result_rows
        return {(r[0], r[1]): bool(r[2]) for r in rows}

    def _rule_tables(self, org_tables: Collection[tuple[str, str]]) -> list[tuple[str, str]]:
        """Those of ``org_tables`` a hunt rule may read: the data database's, on an engine a row policy filters."""
        rows = self._client.query(
            "SELECT name FROM system.tables WHERE database = {db:String} "
            "AND (engine LIKE '%MergeTree' OR engine IN ('MaterializedView', 'Merge', 'View'))",
            parameters={"db": self._database},
        ).result_rows
        readable = {(self._database, r[0]) for r in rows}
        return [t for t in org_tables if t in readable]

    def _fenced_tables(self) -> set[tuple[str, str]]:
        """(db, table) for every table whose tenant policy filters rows for the current tenant role."""
        # A deny policy reads nothing, so a hunt under it would pass over every match.
        return {
            (db, table)
            for name, db, table, roles, using in self._tenant_policies()
            if name == tenant_policy_name(db, table)
            and tenant_role() in roles
            and _SETTING_READ.search(using)
        }

    def _former_tenant_roles(self) -> list[str]:
        """The roles a tenant policy names other than the current one, which a rename leaves."""
        named = {role for _, _, _, roles, _ in self._tenant_policies() for role in roles}
        return sorted(named - {tenant_role()})

    def _existing_roles(self) -> set[str]:
        rows = self._client.query("SELECT name FROM system.roles").result_rows
        return {r[0] for r in rows}

    def _existing_org_roles(self) -> set[str]:
        rows = self._client.query(
            "SELECT name FROM system.roles WHERE name LIKE 'dfe_org_%'"
        ).result_rows
        return {r[0] for r in rows}

    def _existing_org_users(self) -> set[str]:
        rows = self._client.query(
            "SELECT name FROM system.users WHERE name LIKE 'dfe_org_%'"
        ).result_rows
        return {r[0] for r in rows}

    def _existing_group_users(self) -> set[str]:
        rows = self._client.query(
            "SELECT name FROM system.users WHERE startsWith(name, {prefix:String})",
            parameters={"prefix": group_user_prefix()},
        ).result_rows
        return {r[0] for r in rows}

    def _tenant_policies(self) -> list[tuple[str, str, str, list[str], str]]:
        """(short_name, database, table, roles named, filter) of every tenant policy."""
        rows = self._client.query(
            "SELECT short_name, database, table, apply_to_list, select_filter "
            "FROM system.row_policies WHERE short_name LIKE 'dfe_rowpol_%'"
        ).result_rows
        return [(r[0], r[1], r[2], list(r[3]), r[4] or "") for r in rows]

    def tenant_pins(self) -> dict[str, str]:
        """The comma-joined tenant ids each user holding the tenant role is pinned to, by user."""
        policies = self._tenant_policies()
        settings = {name for *_, using in policies for name in _SETTING_READ.findall(using)}
        roles = {role for _, _, _, named, _ in policies for role in named}
        rows = self._client.query(
            "SELECT user_name, value FROM system.settings_profile_elements "
            "WHERE user_name IN (SELECT user_name FROM system.role_grants "
            "WHERE granted_role_name IN {roles:Array(String)}) "
            "AND setting_name IN {names:Array(String)}",
            parameters={
                "names": sorted({tenant_setting(), *settings}),
                "roles": sorted({tenant_role(), *roles}),
            },
        ).result_rows
        # ClickHouse prints a custom setting's value as a quoted literal.
        return {user: (value or "").strip("'") for user, value in rows}

    def _existing_row_policies(self) -> list[tuple[str, str, str]]:
        return [(name, db, table) for name, db, table, _, _ in self._tenant_policies()]

    @staticmethod
    def _droppable_policies(
        policies: Iterable[tuple[str, str, str, list[str], str]],
        made: Collection[tuple[str, str]],
    ) -> list[tuple[str, str, str]]:
        """(short_name, database, table) of each of ``policies`` a reconcile may find stale.

        A deploy puts a table's policy in before the table, so one that names a table not in
        ``made`` is left. It holds a later table of that name as well.
        """
        return [
            (name, db, table)
            for name, db, table, roles, _ in policies
            if (db, table) in made
            or name != tenant_policy_name(db, table)
            or tenant_role() not in roles
        ]

    def refuse_renamed_setting(
        self, tables: Collection[tuple[str, str]], result: ReconcileResult
    ) -> str:
        """Why no policy may move to the tree's tenant setting yet, or empty when each may.

        A user pinned to the former name can set the current one itself, so a policy reading
        the current one wouldn't hold it. Only a user holding this deployment's tenant role counts. On a refusal each of ``tables`` with no policy gets
        a deny one, since nothing else fences it until the tree is put right.

        Args:
            tables: The tables the run fences.
            result: Takes the error of each deny policy ClickHouse refused.
        """
        policies = self._tenant_policies()
        # Every database's policies, since a pinned user reads across them all.
        read = {name for *_, using in policies for name in _SETTING_READ.findall(using)}
        former = sorted(read - {tenant_setting()})
        if not former:
            return ""
        # Another deployment's users on a shared server hold none of these.
        roles = {role for _, db, _, named, _ in policies if db == self._database for role in named}
        # A user pinned under both names can't set either, so it holds no policy back.
        pinned = self._client.query(
            "SELECT DISTINCT user_name FROM system.settings_profile_elements "
            "WHERE user_name IS NOT NULL AND setting_name IN {names:Array(String)} "
            "AND user_name NOT IN (SELECT assumeNotNull(user_name) "
            "FROM system.settings_profile_elements "
            "WHERE user_name IS NOT NULL AND setting_name = {current:String}) "
            "AND user_name IN (SELECT user_name FROM system.role_grants "
            "WHERE granted_role_name IN {roles:Array(String)})",
            parameters={
                "names": former,
                "current": tenant_setting(),
                "roles": sorted({tenant_role(), *roles}),
            },
        ).result_rows
        if not pinned:
            return ""
        held = {
            (db, table)
            for name, db, table, _, _ in policies
            if name == tenant_policy_name(db, table)
        }
        unfenced = [t for t in tables if t not in held]
        if unfenced:
            self._apply(
                render_tenant_axis([], unfenced, former=self._former_tenant_roles()), result
            )
        refusal = (
            f"tenant.setting in {CATALOGUE_REF}.yaml is now {tenant_setting()}, and "
            f"ClickHouse still has users pinned to {', '.join(former)}, so no tenant policy "
            f"was changed. Put {', '.join(former)} back, or drop those users "
            "(system.settings_profile_elements lists them) and reconcile to create them again"
        )
        logger.error("tenant setting renamed under live users", reason=refusal)
        return refusal

    # ---- secret mint-or-reuse -------------------------------------------

    def _hash_for(self, path: str) -> str:
        """sha256 of the secret at ``path`` - reuse if present, else mint + store.

        Reuse is essential: ``CREATE USER IF NOT EXISTS`` never rotates an existing
        user's password, so regenerating every run would desync CH from the store.
        The mint is create-only, so two replicas reconciling together keep one password.
        """
        minted = mint_value()
        if self._secrets is None:
            return hashlib.sha256(minted.encode()).hexdigest()
        plaintext = self._secrets.get_or_none(path)
        if plaintext is None:
            try:
                self._secrets.create(path, minted)
                plaintext = minted
            except SecretAlreadyExistsError:
                # Another replica stored one between this read and the create, so use that one.
                plaintext = self._secrets.get(path)
        return hashlib.sha256(plaintext.encode()).hexdigest()

    def _service_hash(self, role: Any) -> str | None:
        """sha256 for a minted service user, or None when there is no password to set.

        A password the deployment provides wins over mint-or-reuse: a separate pod
        connects with that value, so the user has to carry it. It is also written
        to the store, so a reader of the stored secret gets the password that works.
        """
        path = role.secret_path()
        provided = self._provided.get(role.name, "")
        if not provided:
            return self._hash_for(path) if self._secrets is not None else None
        if self._secrets is not None:
            stored = self._secrets.get_or_none(path)
            if stored != provided:
                self._secrets.put(path, provided)
        return hashlib.sha256(provided.encode()).hexdigest()

    def _principal_hash(self, path: str, label: str, result: ReconcileResult) -> str:
        """:meth:`_hash_for` for an org or group user, recorded in ``result``.

        A name its deleted secret still holds costs that user its password, never the run.
        """
        try:
            pw_hash = self._hash_for(path)
        except SecretNameHeldError as exc:
            logger.warning("CH user password not stored", principal=label, error=str(exc))
            result.errors.append(
                f"the password of {label} was not stored: its deleted secret still holds the name"
            )
            # Not the earlier owner's, which the user would otherwise keep.
            return _unstored_hash()
        result.minted.append(label)
        return pw_hash

    def _user_hashes(
        self, orgs: list[Any], bindings: list[Any], result: ReconcileResult
    ) -> tuple[dict[str, str], dict[str, str]]:
        """The password hash of each org user and each group user, none without a store."""
        org_hashes: dict[str, str] = {}
        group_hashes: dict[str, str] = {}
        if self._secrets is None:
            return org_hashes, group_hashes
        for o in orgs:
            path = org_secret_path(o.name)
            org_hashes[o.name] = self._principal_hash(path, f"org/{o.name}", result)
        for b in bindings:
            path = group_secret_path(b.group)
            group_hashes[b.group] = self._principal_hash(path, f"group/{b.group}", result)
        return org_hashes, group_hashes

    def _service_hashes(self, service_roles: list[Any], result: ReconcileResult) -> dict[str, str]:
        """Hash every minted service user that has a password, recording each in ``result``."""
        hashes: dict[str, str] = {}
        for r in service_roles:
            if not r.mint_user:
                continue
            pw_hash = self._service_hash(r)
            if pw_hash is None:
                continue
            hashes[r.name] = pw_hash
            result.minted.append(f"service/{r.name}")
        return hashes

    def _apply(self, stmts: list[str], result: ReconcileResult) -> set[str]:
        """Run each statement, recording a failure and carrying on with the rest.

        A lost connection is not a bad statement: it raises, so the run reads as
        failed and is retried, rather than as a partial run nobody runs again.

        ClickHouse's error text goes to the log only. ``result.errors`` reaches API
        callers, so it names the statement up to any password hash and nothing more.

        A refused :class:`ReplacingGrant` is followed by its fallback, so the role is
        left holding only the entries ClickHouse accepts. A grant whose ``after``
        statements did not all go through is held back. A user whose :class:`TenantGrant`
        is refused or held back is dropped unless it is already held to those orgs.

        Returns:
            The statements that failed or were held back.
        """
        failed: set[str] = set()
        for stmt in stmts:
            if not failed.isdisjoint(getattr(stmt, "after", ())):
                failed.add(stmt)
                if isinstance(stmt, TenantGrant):
                    self._close_unheld(stmt, result)
                continue
            try:
                self._client.command(stmt)
            except Exception as exc:  # a bad statement must not abort the rest
                if is_connection_error(exc):
                    raise
                head = _statement_head(stmt)
                logger.warning("CH RBAC statement failed", statement=head, error=str(exc))
                result.errors.append(f"{head} failed; the engine log has ClickHouse's reason")
                failed.add(stmt)
                if isinstance(stmt, ReplacingGrant):
                    failed |= self._apply(stmt.fallback(), result)
                elif isinstance(stmt, TenantGrant):
                    self._close_unheld(stmt, result)
        return failed

    def _close_unheld(self, grant: TenantGrant, result: ReconcileResult) -> None:
        """Drop the user of a tenant grant that didn't land, unless its orgs already hold it."""
        if self.tenant_pins().get(grant.user) != grant.pin:
            self._apply([_drop_user(grant.user)], result)

    def _delete_secrets(
        self, dropped: list[tuple[str, str, str, str]], result: ReconcileResult
    ) -> list[str]:
        """Delete the secret of each (user, kind, name, path) about to be dropped.

        A secret goes before its user, so a run stopped between the two finds that user again.

        Returns:
            The users whose secret did not delete.
        """
        if self._secrets is None:
            return []
        stuck: list[str] = []
        for user, kind, name, path in dropped:
            try:
                self._secrets.delete(path)
            except Exception as exc:
                logger.warning("deleting a dropped user's secret failed", user=user, error=str(exc))
                result.errors.append(
                    f"deleting the secret of dropped {kind} {name!r} failed; "
                    "the engine log has the reason"
                )
                stuck.append(user)
                continue
            result.forgotten.append(f"{kind}/{name}")
        return stuck

    def _keep_findable(self, stuck: list[str], failed: set[str], result: ReconcileResult) -> None:
        """Put each dropped user in ``stuck`` back bare, so the next run deletes its secret."""
        for user in stuck:
            if _drop_user(user) not in failed:
                self._apply([render_bare_user(user, _unstored_hash())], result)

    def _materialise(
        self,
        orgs: list[Any],
        tiers: list[Any],
        result: ReconcileResult,
        *,
        keep_orgs: Collection[str] = (),
    ) -> list[str]:
        """The projection DML, or none while the projection tables are not on the server.

        The schema phase creates them, and it may be off or not yet converged. A write
        into a missing table fails the same way on every run, so rendering it would
        hold the reconcile unconverged and retrying after every user and grant applied.
        The tables left out go on ``result.projection_missing``. A server that cannot
        be read raises, as every other read in the run does, so the run is retried.
        """
        database, _orgs, _tiers = meta_projection()
        missing = missing_objects(
            self._client, database=database, object_ids=(META_ORGS_ID, META_TIERS_ID)
        )
        if missing:
            result.projection_missing = missing
            return []
        return render_materialise(orgs, tiers, keep_orgs=keep_orgs)

    def _open_late_tables(
        self,
        known: Collection[tuple[str, str]],
        result: ReconcileResult,
        dbs: list[str] | None = None,
    ) -> list[str]:
        """Fence and open to hunt rules the ``_org_id`` tables made since ``known`` was read.

        A source deployed during a run opened its own table, and replacing the rule
        role's grants with the ones for ``known`` closed it again.

        Returns:
            The statements run.
        """
        late = [t for t in self.discover_org_id_tables(dbs) if t not in known]
        if not late:
            return []
        former = self._former_tenant_roles()
        stmts = render_tenant_axis(late, former=former)
        stmts += render_rule_reads(self._rule_tables(late), former=former)
        self._apply(stmts, result)
        return stmts

    def _retire_tenant_roles(
        self,
        former: list[str],
        org_tables: list[tuple[str, str]],
        deny_tables: list[tuple[str, str]],
        result: ReconcileResult,
    ) -> list[str]:
        """Drop each ``former`` tenant role once each of its holders has the current one.

        A role somebody holds without it, or a policy still names, is left for the next
        run, since dropping it would leave that holder unfiltered.

        Returns:
            The statements run.
        """
        if not former:
            return []
        rows = self._client.query(
            "SELECT granted_role_name, user_name, role_name FROM system.role_grants"
        ).result_rows
        holders: dict[str, set[tuple[str | None, str | None]]] = {}
        for granted, user, role in rows:
            holders.setdefault(granted, set()).add((user, role))
        current = holders.get(tenant_role(), set())
        held = [role for role in former if not holders.get(role, set()) <= current]
        if held:
            logger.warning("former tenant role kept: a holder lacks the current one", roles=held)
        policies = render_tenant_policies(org_tables, deny_tables, former=held)
        self._apply(policies, result)
        named = self._former_tenant_roles()
        drops = [
            f"DROP ROLE IF EXISTS {quote_identifier(role)}" for role in former if role not in named
        ]
        self._apply(drops, result)
        return policies + drops

    # ---- pure render -----------------------------------------------------

    @staticmethod
    def _render_service_identities(
        service_roles: list[Any], service_hashes: dict[str, str]
    ) -> list[str]:
        """Each service role, then its minted user where it has a password hash."""
        stmts: list[str] = []
        for r in service_roles:
            stmts += render_service_role(r)
            if r.mint_user and r.name in service_hashes:
                stmts += render_service_user(r, service_hashes[r.name])
        return stmts

    def _render_rule_role(
        self,
        service_roles: list[Any],
        service_hashes: dict[str, str],
        rule_tables: Collection[tuple[str, str]],
        fenced: Collection[tuple[str, str]],
        former: Collection[str],
    ) -> list[str]:
        """The role a hunt rule runs under, or none while the runner has no minted user."""
        runner = next((r for r in service_roles if r.name == HUNT_RUNNER), None)
        if runner is None or not runner.mint_user or runner.name not in service_hashes:
            return []
        return render_rule_role(
            runner, database=self._database, tables=rule_tables, fenced=fenced, former=former
        )

    def render_all(
        self,
        *,
        tiers: list[Any],
        service_roles: list[Any],
        orgs: list[Any],
        bindings: list[Any],
        org_tables: list[tuple[str, str]],
        service_hashes: dict[str, str],
        group_hashes: dict[str, str],
        org_hashes: dict[str, str],
        deny_tables: list[tuple[str, str]] | None = None,
        rule_tables: Collection[tuple[str, str]] = (),
        fenced: Collection[tuple[str, str]] = (),
        existing_roles: Collection[str] | None = None,
        missing_roles: list[str] | None = None,
        former: Collection[str] = (),
        pin_names: Collection[str] = (),
    ) -> list[str]:
        """Full ordered DDL (spec 7), pure given ``org_tables`` and the minted ``*_hashes``.

        The order is tiers -> service roles -> tenant axis -> hunt rule role -> org users -> group users.
        Resolves ``{db}`` in the grants, so calling this directly on the seeds
        renders the same DDL ``reconcile`` applies.

        ``rule_tables`` are the ``_org_id`` tables a hunt rule may read, and ``fenced``
        every table holding its tenant policy before this run.

        ``existing_roles`` are the roles already on the server. With it, each user is
        granted only the roles that exist or that this render creates, so its
        replacing GRANT cannot fail whole and leave a demoted user its old roles. A
        user whose tier role is missing is dropped. Each role left out is appended
        to ``missing_roles`` as ``<role> for <user>``. None grants every role named.

        ``former`` are the names the tenant role had before a rename. Every policy names
        them beside the current one, and each user keeps its roles until all of them do.
        ``pin_names`` are the settings each user is pinned under, by default the current one.
        """
        tiers = resolve_grant_databases(tiers, self._database)
        service_roles = resolve_grant_databases(service_roles, self._database)
        stmts: list[str] = []
        for t in tiers:
            stmts += render_tier(t)
        stmts += self._render_service_identities(service_roles, service_hashes)
        default_analyst = _default_tier_name(tiers, "analyst")
        stmts += render_tenant_axis(org_tables, deny_tables, former=former)
        policies = render_tenant_policies(org_tables, deny_tables or (), former=former)
        stmts += self._render_rule_role(service_roles, service_hashes, rule_tables, fenced, former)
        available = (
            None
            if existing_roles is None
            else {*existing_roles, tenant_role()}
            | {t.role() for t in tiers}
            | {t.client_key_role() for t in tiers if t.has_client_key_quota()}
            | {r.role() for r in service_roles}
        )
        return stmts + self._render_users(
            orgs,
            bindings,
            default_analyst,
            org_hashes,
            group_hashes,
            tiers=tiers,
            available=available,
            missing=missing_roles if missing_roles is not None else [],
            after=policies if former else (),
            pin_names=pin_names,
        )

    @staticmethod
    def _render_users(
        orgs: list[Any],
        bindings: list[Any],
        default_analyst: str,
        org_hashes: dict[str, str],
        group_hashes: dict[str, str],
        *,
        tiers: list[Any],
        available: set[str] | None,
        missing: list[str],
        after: Collection[str] = (),
        pin_names: Collection[str] = (),
        tenant_roles: Collection[str] = (),
    ) -> list[str]:
        """Each org user, then each group user, that has a password hash.

        Only a group user holds its tier's client key role. An org user's password is
        handed out, so a client key it sends is its holder's own choice.
        """
        client_key_roles = {t.name: t.client_key_role() for t in tiers if t.has_client_key_quota()}

        def pinned(user: str, pw_hash: str, tier_role: str, org_ids: list[str], extra=()):
            absent = [
                r for r in (tier_role, *extra) if available is not None and r not in available
            ]
            missing.extend(f"{role} for {user}" for role in absent)
            if tier_role in absent:
                return [_drop_user(user)]
            return render_pinned_user(
                user,
                pw_hash,
                tier_role=tier_role,
                org_ids=org_ids,
                extra_roles=[r for r in extra if r not in absent],
                after=after,
                pin_names=pin_names,
                tenant_roles=tenant_roles,
            )

        stmts: list[str] = []
        # The org's pinned user: the identity its hyperdx team connects as.
        orgs_by_name = {o.name: o for o in orgs}
        for o in orgs:
            if o.name not in org_hashes:
                continue  # no minted secret (no secrets store) -> skip the user
            stmts += pinned(
                org_user_name(o.name),
                org_hashes[o.name],
                role_name(default_analyst),
                org_tenant_ids(o),
            )
        for b in bindings:
            if b.group not in group_hashes:
                continue
            tier = b.tier or default_analyst
            # A binding to an org not listed raises, as no org ids would mean no tenant pin.
            org = orgs_by_name[b.org] if b.org else None
            org_ids = org_tenant_ids(org) if org is not None else []
            extra = [role_name(r) for r in getattr(b, "ch_roles", [])]
            if tier in client_key_roles:
                extra.append(client_key_roles[tier])
            stmts += pinned(b.user(), group_hashes[b.group], role_name(tier), org_ids, extra)
        return stmts

    def _repin_users(
        self,
        tiers: list[Any],
        orgs: list[Any],
        bindings: list[Any],
        result: ReconcileResult,
    ) -> None:
        """Give each user in ClickHouse its current roles and ids while the policies stay put.

        The ids are pinned under each setting the policies read, with the roles they name.
        """
        policies = self._tenant_policies()
        pin_names = {name for *_, using in policies for name in _SETTING_READ.findall(using)}
        tenant_roles = {role for _, _, _, roles, _ in policies for role in roles}
        present = self._existing_org_users() | self._existing_group_users()
        bindings = [b for b in bindings if b.user() in present]
        # A group's org may have no user of its own yet, so orgs itself stays whole.
        org_hashes, group_hashes = self._user_hashes(
            [o for o in orgs if org_user_name(o.name) in present], bindings, result
        )
        missing: list[str] = []
        stmts = self._render_users(
            orgs,
            bindings,
            _default_tier_name(tiers, "analyst"),
            org_hashes,
            group_hashes,
            tiers=tiers,
            available=self._existing_roles(),
            missing=missing,
            pin_names=sorted(pin_names),
            tenant_roles=sorted(tenant_roles),
        )
        result.errors += [f"role {entry} not granted: it does not exist" for entry in missing]
        self._apply(stmts, result)

    def _drop_offboarded(
        self,
        orgs: list[Any],
        bindings: list[Any],
        unreadable_orgs: Collection[str],
        held: set[str],
        result: ReconcileResult,
    ) -> None:
        """Drop the users of orgs and groups that are gone, bar those in ``held``."""
        group_users = self._existing_group_users() - held
        org_users = self._existing_org_users() - held
        result.dropped = compute_drops(
            set(),
            [],
            org_users,
            orgs,
            [],
            existing_group_users=group_users,
            bindings=bindings,
        )
        kept = {o.name for o in orgs} | set(unreadable_orgs)
        stuck = self._delete_secrets(
            _dropped_secrets(org_users, kept, group_users, bindings), result
        )
        failed = self._apply(result.dropped, result)
        self._keep_findable(stuck, failed, result)

    # ---- reconcile -------------------------------------------------------

    def reconcile(
        self,
        *,
        tiers: list[Any],
        service_roles: list[Any],
        orgs: list[Any],
        bindings: list[Any],
        unreadable_orgs: Collection[str] = (),
        held_orgs: Collection[str] = (),
        held_groups: Collection[str] = (),
    ) -> ReconcileResult:
        """Discover, mint, render, apply, and drop-stale, idempotently.

        ``unreadable_orgs`` keep their secrets. ``held_orgs`` and ``held_groups``, whose
        files can't be read, keep their users as well.
        """
        result = ReconcileResult()
        held = {org_user_name(name) for name in held_orgs}
        held |= {GroupChBinding(group=name).user() for name in held_groups}
        if held:
            logger.warning("CH users kept: their files can't be read", users=sorted(held))
        # Resolve {db} before anything reads the grants: the granted-db list the
        # deny policies are built from is parsed straight out of them.
        tiers = resolve_grant_databases(tiers, self._database)
        service_roles = resolve_grant_databases(service_roles, self._database)
        # Read before the tables, so the policy of a source deployed meanwhile is never one to drop.
        policies = self._tenant_policies()
        # One list says which tables exist and which need a policy, so a replica that lags can close a table for one run and never open it.
        # It comes before the _org_id list, so a table made in between isn't taken for one without the column.
        tables = self.discover_tables(_tenant_granted_dbs(tiers))
        existing_policies = self._droppable_policies(policies, tables)
        org_tables = self.discover_org_id_tables()
        org_set = set(org_tables)
        deny_tables = [t for t, fenced in tables.items() if fenced and t not in org_set]
        if deny_tables:
            logger.info(
                "tenant deny-policy over non-_org_id tables in granted dbs",
                count=len(deny_tables),
            )

        refusal = self.refuse_renamed_setting([*org_tables, *deny_tables], result)
        if refusal:
            self._drop_offboarded(orgs, bindings, unreadable_orgs, held, result)
            self._repin_users(tiers, orgs, bindings, result)
            result.errors.append(refusal)
            return result

        service_hashes = self._service_hashes(service_roles, result)
        org_hashes, group_hashes = self._user_hashes(orgs, bindings, result)

        missing_roles: list[str] = []
        existing_roles = self._existing_roles()
        former = self._former_tenant_roles()
        stmts = self.render_all(
            tiers=tiers,
            service_roles=service_roles,
            orgs=orgs,
            bindings=bindings,
            org_tables=org_tables,
            service_hashes=service_hashes,
            group_hashes=group_hashes,
            org_hashes=org_hashes,
            deny_tables=deny_tables,
            rule_tables=self._rule_tables(org_tables),
            fenced=self._fenced_tables(),
            existing_roles=existing_roles,
            missing_roles=missing_roles,
            former=former,
            # A table whose policy is refused goes on reading the name it had.
            pin_names=sorted(
                {tenant_setting()}
                | {name for *_, using in policies for name in _SETTING_READ.findall(using)}
            ),
        )
        for entry in missing_roles:
            logger.warning("CH RBAC role not granted: it does not exist", role=entry)
            result.errors.append(f"role {entry} not granted: it does not exist")
        existing_group_users = self._existing_group_users() - held
        existing_org_users = self._existing_org_users() - held
        drops = compute_drops(
            self._existing_org_roles(),
            existing_policies,
            existing_org_users,
            orgs,
            org_tables,
            deny_tables,
            existing_group_users=existing_group_users,
            bindings=bindings,
            rule_role_exists=hunt_rule_role() in existing_roles,
        )
        materialise = self._materialise(orgs, tiers, result, keep_orgs=unreadable_orgs)

        kept = {o.name for o in orgs} | set(unreadable_orgs)
        stuck = self._delete_secrets(
            _dropped_secrets(existing_org_users, kept, existing_group_users, bindings), result
        )
        failed = self._apply(stmts + drops + materialise, result)
        self._keep_findable(stuck, failed, result)
        retired = self._retire_tenant_roles(former, org_tables, deny_tables, result)
        late = self._open_late_tables(org_set, result)
        result.statements = stmts + materialise + retired + late
        result.dropped = drops

        if result.errors:
            logger.warning(
                "CH RBAC reconcile completed with errors", error_count=len(result.errors)
            )
        else:
            logger.info(
                "CH RBAC reconciled",
                statements=len(stmts),
                dropped=len(drops),
                minted=len(result.minted),
                forgotten=len(result.forgotten),
            )
        return result

    def reconcile_service_roles(self, service_roles: list[Any]) -> ReconcileResult:
        """Reconcile the service roles, their minted users, and what a hunt rule runs under.

        The service identities are least privilege for the engine's own workers, so a
        deployment with tenant isolation off still gets them. A hunt is held to its orgs
        there too, so the data database's ``_org_id`` tables get their tenant policies,
        which apply to nobody but a holder of the tenant role. Touches no tier, org or
        group, and drops nothing.
        """
        result = ReconcileResult()
        service_roles = resolve_grant_databases(service_roles, self._database)
        org_tables = self.discover_org_id_tables([self._database])
        refusal = self.refuse_renamed_setting(org_tables, result)
        if refusal:
            result.errors.append(refusal)
            return result
        hashes = self._service_hashes(service_roles, result)
        stmts = self._render_service_identities(service_roles, hashes)
        former = self._former_tenant_roles()
        rule_role = self._render_rule_role(
            service_roles, hashes, self._rule_tables(org_tables), self._fenced_tables(), former
        )
        if rule_role:
            stmts += render_tenant_axis(org_tables, former=former) + rule_role
        self._apply(stmts, result)
        if rule_role:
            stmts += self._open_late_tables(org_tables, result, [self._database])
        result.statements = stmts
        if result.errors:
            logger.warning(
                "CH service roles reconciled with errors", error_count=len(result.errors)
            )
        else:
            logger.info(
                "CH service roles reconciled", statements=len(stmts), minted=len(result.minted)
            )
        return result


class TenantFenceError(RuntimeError):
    """ClickHouse refused the tenant policy of a table the fence was asked for."""


class TenantSettingRenamedError(TenantFenceError):
    """The tenant setting was renamed under pinned users, which the message says how to mend."""


def fence_tables(
    admin_client: Any,
    *,
    database: str = "",
    tables: Collection[str] | None = None,
    tiers: list[Any] | None = None,
    with_unfenced: bool = False,
    ahead: Mapping[str, bool] | None = None,
    require_reads: bool = False,
) -> int:
    """Re-apply the tenant row policies alone, and report how many statements ran.

    Sources create their table one-per-source at deploy time, and the tier grant is
    database-wide, so a new table is readable the instant it exists. Only its row
    policy waits for a reconcile. Running this on deploy closes that window. It mints
    nothing and touches no user, but it runs two statements a table, one after another.

    It reaches only the databases the tiers grant, since a table anywhere else is
    not one a tenant can read, so a server shared with other deployments keeps
    their tables' policies as they were. A full reconcile covers every database.

    ``tables`` limits the policies to those tables of the reconciler's database. None fences every table discovered. The tenant role and its system grants are applied either way, since a policy names the role.

    Each fenced table a hunt rule may read is opened to the hunt rule role after its policy, so a hunt on a new source runs without waiting for a reconcile.

    ``with_unfenced`` adds to ``tables`` every table holding no tenant policy, so a fence that failed on one deploy is applied by the next.

    ``ahead`` names tables of the reconciler's database about to be made, each with whether it carries ``_org_id``, so the policy stands before the table does.

    ``require_reads`` raises as well where the hunt rule role did not get its read of ``tables``.

    A tree that renames the tenant setting under pinned users runs none of this (:meth:`ChRbacReconciler.refuse_renamed_setting`).

    Raises:
        TenantFenceError: ClickHouse refused a policy of ``tables``, or of any table where that is None, or the tenant setting was renamed under pinned users. Every other statement has run by then.
    """
    reconciler = ChRbacReconciler(admin_client, database=database or None)
    resolved = resolve_grant_databases(list(tiers or default_tiers()), reconciler._database)
    granted = _tenant_granted_dbs(resolved)
    reachable = [t for t, fenced in reconciler.discover_tables(granted).items() if fenced]
    org_tables = reconciler.discover_org_id_tables(granted)
    org_set = set(org_tables)
    deny_tables = [t for t in reachable if t not in org_set]
    coming: list[tuple[str, str]] = []
    for name, has_org_id in (ahead or {}).items():
        table = (reconciler._database, name)
        if table not in {*reachable, *org_set} and table[0] in granted:
            (org_tables if has_org_id else deny_tables).append(table)
            if has_org_id and require_reads:
                coming.append(table)
    denied = ReconcileResult()
    if refusal := reconciler.refuse_renamed_setting([*org_tables, *deny_tables], denied):
        # A deny policy that landed still leaves tenants unable to read the table.
        raise TenantSettingRenamedError(refusal)
    asked = {*org_tables, *deny_tables}
    if tables is not None:
        asked = {(reconciler._database, name) for name in tables}
        wanted = set(asked)
        if with_unfenced:
            held = set(reconciler._existing_row_policies())
            wanted |= {
                (db, table)
                for db, table in (*org_tables, *deny_tables)
                if (tenant_policy_name(db, table), db, table) not in held
            }
        org_tables = [t for t in org_tables if t in wanted]
        deny_tables = [t for t in deny_tables if t in wanted]

    applied = 0
    failed: set[str] = set()
    former = reconciler._former_tenant_roles()
    pending = render_tenant_axis(org_tables, deny_tables, former=former)
    # A caller that needs the read gets it now, since nothing else grants it when the table lands.
    pending += render_rule_reads(
        [*reconciler._rule_tables(org_tables), *(t for t in coming if t in org_tables)],
        former=former,
    )
    while pending:
        stmt = pending.pop(0)
        if not failed.isdisjoint(getattr(stmt, "after", ())):
            failed.add(stmt)
            continue
        try:
            admin_client.command(stmt)
            applied += 1
        except Exception as exc:
            failed.add(stmt)
            logger.warning("tenant fence statement failed", statement=stmt[:60], error=str(exc))
            if isinstance(stmt, ReplacingGrant):
                pending[:0] = stmt.fallback()
    logger.info(
        "tenant fence applied",
        statements=applied,
        org_tables=len(org_tables),
        deny_tables=len(deny_tables),
    )
    required = render_tenant_policies(
        [t for t in org_tables if t in asked],
        [t for t in deny_tables if t in asked],
        former=former,
    )
    if require_reads and (reads := [t for t in org_tables if t in asked]):
        if readable := [*reconciler._rule_tables(reads), *(t for t in coming if t in reads)]:
            required += render_rule_reads(readable, former=former)
    if refused := failed.intersection(required):
        raise TenantFenceError(f"ClickHouse did not take {len(refused)} tenant access statements")
    return applied


def reconcile_ch_rbac(
    admin_client: Any,
    *,
    secrets_store: Any = None,
    orgs: list[Any] | None = None,
    tiers: list[Any] | None = None,
    service_roles: list[Any] | None = None,
    bindings: list[Any] | None = None,
    provided_passwords: Mapping[str, str] | None = None,
    unreadable_orgs: Collection[str] = (),
    held_orgs: Collection[str] = (),
    held_groups: Collection[str] = (),
) -> ReconcileResult:
    """The one entry point to reconcile the CH-RBAC config into ClickHouse.

    Defaults to the SEEDED tiers + service roles. Pass explicit lists to override
    (e.g. once tiers load from gitcrud). ``bindings`` come from
    ``derive_group_bindings`` over the RBAC group store. ``secrets_store`` (the
    scalo.secrets interface) enables minting the service/group USERS - without it only
    tiers, roles, org row policies and service users with a ``provided_passwords``
    entry reconcile. Used by app.py startup and the governance API endpoint.
    """
    reconciler = ChRbacReconciler(
        admin_client, secrets_store=secrets_store, provided_passwords=provided_passwords
    )
    return reconciler.reconcile(
        tiers=tiers if tiers is not None else default_tiers(),
        service_roles=service_roles if service_roles is not None else default_service_roles(),
        orgs=orgs or [],
        bindings=bindings or [],
        unreadable_orgs=unreadable_orgs,
        held_orgs=held_orgs,
        held_groups=held_groups,
    )


def reconcile_ch_service_roles(
    admin_client: Any,
    *,
    secrets_store: Any = None,
    service_roles: list[Any] | None = None,
    provided_passwords: Mapping[str, str] | None = None,
) -> ReconcileResult:
    """Reconcile the service roles, their users and the hunt rule role, defaulting to the seeded set.

    What app.py startup runs when tenant isolation is off, so the engine's workers
    still get their least-privilege identities.
    """
    reconciler = ChRbacReconciler(
        admin_client, secrets_store=secrets_store, provided_passwords=provided_passwords
    )
    return reconciler.reconcile_service_roles(
        service_roles if service_roles is not None else default_service_roles()
    )
