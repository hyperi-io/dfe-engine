#  Project:      dfe-engine
#  File:         governance/ch/render.py
#  Purpose:      Pure config -> ClickHouse DDL rendering (no cluster, unit-testable)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Pure rendering of the CH RBAC config into idempotent ClickHouse DDL.

Every function is ``config -> list[str]`` with no I/O, so the whole DDL surface is
unit-testable without a cluster (spec section 7). The reconciler executes these +
also writes them as gitops ``.sql`` artifacts so CH can be rebuilt from git.

Identifiers are backtick-quoted so names with hyphens (e.g. an org ``soc-ap``)
stay valid. All statements are convergent: ``IF NOT EXISTS`` creates, and an
``ALTER`` re-asserts mutable state (settings, quotas, pins) so edits reach
objects that already exist.
"""

from collections.abc import Collection
from typing import Any, Self

from dfe_schemas.render import Renderer

from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.clickhouse.role_catalogue import tenant_setting

from .models import (
    ChServiceRole,
    ChTier,
    hunt_rule_role,
    meta_projection,
    tenant_pin,
    tenant_policy_name,
    tenant_role,
    tenant_system_grants,
)


def _settings_kv(settings: dict[str, int]) -> str:
    """``k1 = v1, k2 = v2`` for a quota's maxima, sorted for stable diffs."""
    return ", ".join(f"{k} = {v}" for k, v in sorted(settings.items()))


# A profile's settings render through dfe-schemas, so the schema phase and this
# reconciler write the same constraints to the same profile.
_profile_settings = Renderer.profile_settings

# Held at the server's values, so no SETTINGS clause takes a statement out of the query log.
_QUERY_LOG_HELD = ", ".join(
    f"{name} CONST"
    for name in (
        "log_queries",
        "log_queries_cut_to_length",
        "log_queries_min_query_duration_ms",
        "log_queries_min_type",
        "log_queries_probability",
    )
)


class FencedGrant(str):
    """A statement run only when every statement in ``after`` went through.

    A grant opening a table to a fenced role names the statements that fence it, so a
    refused policy leaves the table closed rather than open. The drop of a policy names
    the revoke of the read it fenced.
    """

    after: tuple[str, ...]

    def __new__(cls, sql: str, *, after: Collection[str]) -> Self:
        """The statement *sql*, held back when any of *after* failed."""
        stmt = super().__new__(cls, sql)
        stmt.after = tuple(after)
        return stmt


class TenantGrant(FencedGrant):
    """The role grant of a user pinned to its orgs, which mustn't keep wider reads if refused."""

    user: str
    pin: str

    def __new__(cls, sql: str, *, after: Collection[str], user: str, pin: str) -> Self:
        """The grant *sql* to *user*, pinned to *pin*."""
        stmt = super().__new__(cls, sql, after=after)
        stmt.user = user
        stmt.pin = pin
        return stmt


class ReplacingGrant(str):
    """A statement leaving a role holding exactly ``grants``, and what to run if it is refused.

    ClickHouse refuses the whole statement over one malformed entry, and the role
    then keeps every privilege it held. :meth:`fallback` revokes them all and grants
    each entry on its own, so a refused list fails closed. ``after`` holds it back as it
    does a :class:`FencedGrant`.
    """

    role: str
    grants: tuple[str, ...]
    after: tuple[str, ...]

    def __new__(cls, role: str, grants: list[str], *, after: Collection[str] = ()) -> Self:
        """The statement for *role* holding *grants*, or revoking everything when there are none."""
        if grants:
            sql = f"GRANT {', '.join(grants)} TO {role} WITH REPLACE OPTION"
        else:
            sql = f"REVOKE ALL ON *.* FROM {role}"
        stmt = super().__new__(cls, sql)
        stmt.role = role
        stmt.grants = tuple(grants)
        stmt.after = tuple(after)
        return stmt

    def fallback(self) -> list[str]:
        """Revoke every privilege, then grant each entry alone."""
        return [f"REVOKE ALL ON *.* FROM {self.role}"] + [
            f"GRANT {grant} TO {self.role}" for grant in self.grants
        ]


# Counted per client key a request names, else per user.
_KEYED_BY_CLIENT = "client_key, user_name"


def _quota(tier: ChTier, name: str, keyed_by: str, *, to: str) -> list[str]:
    """Create the quota *name* with the tier's maxima, then re-assert all of it."""
    body = (
        f"{quote_identifier(name)} KEYED BY {keyed_by} FOR INTERVAL {tier.quota_interval()} "
        f"MAX {_settings_kv(tier.quota_maxima())} TO {to}"
    )
    return [f"CREATE QUOTA IF NOT EXISTS {body}", f"ALTER QUOTA {body}"]


def render_tier(tier: ChTier) -> list[str]:
    """DDL for a quota tier: role -> settings profile -> quota -> grants -> attach.

    Order matters (spec 7 step 1). The role comes FIRST because the quota is
    assigned ``TO`` it, and ClickHouse rejects a quota naming a role that does not
    exist yet (UNKNOWN_ROLE) - which only shows up against a cluster where the
    role was not already present. The profile and quota in turn precede the
    ``ALTER ROLE`` that attaches them. Every statement is idempotent, and the
    grant replaces the role's privileges, so one dropped from the tier is revoked.

    An analyst tier has two quotas with the same maxima. A user counts by its own name,
    whatever client key it sends, unless it holds the tier's client key role.
    """
    role = quote_identifier(tier.role())
    stmts: list[str] = [f"CREATE ROLE IF NOT EXISTS {role}"]

    if tier.settings:
        prof = quote_identifier(tier.profile())
        kv = _profile_settings(tier.settings)
        # Create-then-alter so edits to an existing profile converge. A bare
        # IF NOT EXISTS silently ignores changed settings forever.
        stmts.append(f"CREATE SETTINGS PROFILE IF NOT EXISTS {prof}")
        stmts.append(f"ALTER SETTINGS PROFILE {prof} SETTINGS {kv}")

    if tier.has_client_key_quota():
        # ClickHouse holds a user to one quota, so a holder of the client key role is on that one alone.
        keyed = quote_identifier(tier.client_key_role())
        stmts.append(f"CREATE ROLE IF NOT EXISTS {keyed}")
        stmts += _quota(tier, tier.client_key_quota_name(), _KEYED_BY_CLIENT, to=keyed)
        stmts += _quota(tier, tier.quota_name(), "user_name", to=f"{role} EXCEPT {keyed}")
    elif tier.quota:
        stmts += _quota(tier, tier.quota_name(), _KEYED_BY_CLIENT, to=role)

    stmts.append(ReplacingGrant(role, list(tier.grants)))
    if tier.settings:
        stmts.append(f"ALTER ROLE {role} SETTINGS PROFILE {quote_identifier(tier.profile())}")
    return stmts


def render_service_role(role_def: ChServiceRole) -> list[str]:
    """DDL for a fixed service role (profile + role + grants + attach).

    The minted USER (when ``mint_user`` is set) is created by the reconciler,
    which holds the freshly minted secret - kept out of this pure path. The grant
    replaces the role's privileges, as the schema phase's apply of the role does.
    """
    role = quote_identifier(role_def.role())
    stmts: list[str] = []

    if role_def.settings:
        prof = quote_identifier(role_def.profile())
        stmts.append(f"CREATE SETTINGS PROFILE IF NOT EXISTS {prof}")
        stmts.append(
            f"ALTER SETTINGS PROFILE {prof} SETTINGS {_profile_settings(role_def.settings)}"
        )

    stmts.append(f"CREATE ROLE IF NOT EXISTS {role}")
    stmts.append(ReplacingGrant(role, list(role_def.grants)))
    if role_def.settings:
        stmts.append(f"ALTER ROLE {role} SETTINGS PROFILE {quote_identifier(role_def.profile())}")
    return stmts


def render_bare_user(user: str, pw_hash: str) -> str:
    """DDL for a user holding no role or grant, created only where it is absent."""
    return (
        f"CREATE USER IF NOT EXISTS {quote_identifier(user)} "
        f"IDENTIFIED WITH sha256_hash BY {quote_literal(pw_hash)}"
    )


def render_service_user(role_def: ChServiceRole, pw_hash: str) -> list[str]:
    """DDL for a minted service USER (``mint_user``): create + grant its role.

    Separate from ``render_service_role`` because it carries the freshly minted
    password hash. The reconciler calls it only after minting the secret.

    The ALTER re-asserts the password every reconcile. ``CREATE USER IF NOT
    EXISTS`` sets a password only when it FIRST creates the user, so an already
    existing user keeps whatever hash it was born with - and the served secret
    (``ch/service/<name>``) is the source of truth, so any drift between the two
    is a hard CH auth failure (code 516) until the user is realigned. The ALTER
    converges the user to the stored secret's hash on every run. It is a no-op
    when they already match.
    """
    qu = quote_identifier(role_def.user())
    stmts = [
        f"CREATE USER IF NOT EXISTS {qu} IDENTIFIED WITH sha256_hash BY {quote_literal(pw_hash)}",
        f"ALTER USER {qu} IDENTIFIED WITH sha256_hash BY {quote_literal(pw_hash)}",
        f"GRANT {quote_identifier(role_def.role())} TO {qu}",
    ]
    if role_def.settings:
        stmts.append(f"ALTER USER {qu} SETTINGS PROFILE {quote_identifier(role_def.profile())}")
    return stmts


def _tenant_predicate() -> str:
    return f"has(splitByChar(',', getSetting('{tenant_setting()}')), _org_id)"


def render_tenant_policies(
    tables: Collection[tuple[str, str]],
    deny_tables: Collection[tuple[str, str]] = (),
    *,
    former: Collection[str] = (),
) -> list[str]:
    """The policies of :func:`render_tenant_axis`, on their own."""
    role = ", ".join(quote_identifier(name) for name in (tenant_role(), *former))
    stmts: list[str] = []
    for db, table in tables:
        stmts += _tenant_policy(db, table, using=_tenant_predicate(), role=role)
    for db, table in deny_tables:
        stmts += _tenant_policy(db, table, using="0", role=role)
    return stmts


def render_tenant_axis(
    tables: list[tuple[str, str]],
    deny_tables: list[tuple[str, str]] | None = None,
    *,
    former: Collection[str] = (),
) -> list[str]:
    """DDL for the SHARED tenant axis: one role, its system grants, a policy per table.

    Each policy is RESTRICTIVE. The predicate reads the caller's pinned ``SQL_current_tenant_id`` (comma-joined
    tenant ids), so ONE policy set serves every org - adding an org adds a pinned
    user and nothing here. ``tables`` is the list of ``(db, table)`` that actually
    carry ``_org_id`` (discovered from ``system.columns``).

    ``deny_tables`` are tenant-reachable tables that carry NO ``_org_id``. The
    row policies only cover ``_org_id`` tables, but the analyst tier grants
    ``SELECT ON <db>.*``, so an un-annotated table in a granted db is read in full
    by every org (the hunt orchestration tables are this class). Each gets a
    RESTRICTIVE ``USING 0`` policy so a tenant reads nothing from it.

    ``former`` are the names the tenant role had before a rename. Every policy keeps naming
    them, so a user not yet granted the current role stays filtered.

    RESTRICTIVE-only is required (spec 5.2): a user not holding
    ``dfe_tenant_role`` is targeted by no policy and reads ALL rows. A holder reads
    only its pinned ids. NEVER emit a PERMISSIVE policy here - it would flip the
    table to default-deny. ``getSetting`` on a holder with NO pin throws, so a
    misconfigured grant fails closed and loudly rather than leaking.
    """
    role = quote_identifier(tenant_role())
    stmts: list[str] = [f"CREATE ROLE IF NOT EXISTS {role}"]
    # Under select_from_system_db_requires_grant the system database is
    # deny-by-default, so the embedded HyperDX cannot build a field list without
    # these four. The server config alone would leave a tenant staring at an
    # empty source.
    stmts.append(ReplacingGrant(role, list(tenant_system_grants())))
    return stmts + render_tenant_policies(tables, deny_tables or (), former=former)


def _tenant_policy(db: str, table: str, *, using: str, role: str) -> list[str]:
    """Create one table's tenant policy, then re-assert its filter in place.

    Both kinds share the one name, so a table that gains or loses ``_org_id``
    already holds a policy under it and ``IF NOT EXISTS`` alone would keep the old
    filter forever. The ALTER changes the filter in one step, so the table is
    never left with no restrictive policy at all.
    """
    policy = quote_identifier(tenant_policy_name(db, table))
    target = f"{quote_identifier(db)}.{quote_identifier(table)}"
    body = f"AS RESTRICTIVE FOR SELECT USING {using} TO {role}"
    return [
        f"CREATE ROW POLICY IF NOT EXISTS {policy} ON {target} {body}",
        f"ALTER ROW POLICY {policy} ON {target} {body}",
    ]


def _rule_role_base() -> tuple[str, str]:
    """Create the rule role, then give it the tenant role every read it is granted relies on."""
    role = quote_identifier(hunt_rule_role())
    return (
        f"CREATE ROLE IF NOT EXISTS {role}",
        f"GRANT {quote_identifier(tenant_role())} TO {role}",
    )


def _select_on(db: str, table: str) -> str:
    return f"SELECT ON {quote_identifier(db)}.{quote_identifier(table)}"


def render_policy_drop(policy: str, db: str, table: str, *, closes_rule_read: bool) -> list[str]:
    """DDL dropping *policy*, after the hunt rule role's read of the table where it fenced one."""
    drop = f"DROP ROW POLICY IF EXISTS {quote_identifier(policy)} ON {quote_identifier(db)}.{quote_identifier(table)}"
    if not closes_rule_read:
        return [drop]
    revoke = f"REVOKE {_select_on(db, table)} FROM {quote_identifier(hunt_rule_role())}"
    return [revoke, FencedGrant(drop, after=(revoke,))]


def render_rule_reads(
    tables: Collection[tuple[str, str]], *, former: Collection[str] = ()
) -> list[str]:
    """DDL letting a hunt rule read ``tables``, each only once its tenant policy is in place.

    Runs after :func:`render_tenant_axis` has rendered the same tables' policies with the
    same ``former``.
    """
    role = quote_identifier(hunt_rule_role())
    base = _rule_role_base()
    return [
        *base,
        *(
            FencedGrant(
                f"GRANT {_select_on(db, table)} TO {role}",
                after=(*base, *render_tenant_policies([(db, table)], former=former)),
            )
            for db, table in tables
        ),
    ]


def render_rule_role(
    runner: ChServiceRole,
    *,
    database: str,
    tables: Collection[tuple[str, str]],
    fenced: Collection[tuple[str, str]],
    former: Collection[str] = (),
) -> list[str]:
    """DDL for the role a hunt rule's statement runs under, and its grant to the runner's user.

    The role holds the tenant role, INSERT on ``database`` and SELECT on each of
    ``tables``, so ClickHouse refuses a table with no tenant policy rather than read it in
    full. It takes nothing from the runner's own grants, which rule text must not reach.

    The grant to the user comes last, so a runner waiting for the role finds the tables
    open. The role is never a default one, or the runner's own reads would be fenced too.

    Args:
        runner: The runner's service role.
        database: The data database.
        tables: The ``_org_id`` tables a rule may read, whose policies are rendered before this.
        fenced: Those holding a tenant policy before this run. They stay readable
            throughout. The rest open once their policy is in place.
        former: The former tenant roles those policies were rendered with.
    """
    role = quote_identifier(hunt_rule_role())
    user = quote_identifier(runner.user())
    base = _rule_role_base()
    held = [f"INSERT ON {quote_identifier(database)}.*"]
    held += [_select_on(db, table) for db, table in tables if (db, table) in fenced]
    own_reads = f"ALTER USER {user} DEFAULT ROLE ALL EXCEPT {role}"
    return [
        *base,
        ReplacingGrant(role, held, after=base),
        *render_rule_reads([t for t in tables if t not in fenced], former=former)[len(base) :],
        own_reads,
        FencedGrant(f"GRANT {role} TO {user}", after=(*base, own_reads)),
    ]


def render_pinned_user(
    user: str,
    pw_hash: str,
    *,
    tier_role: str,
    org_ids: list[str],
    extra_roles: list[str] | None = None,
    after: Collection[str] = (),
    pin_names: Collection[str] = (),
    tenant_roles: Collection[str] = (),
) -> list[str]:
    """DDL for a tenant-scoped (or unrestricted) CH user.

    With ``org_ids``: grant the shared tenant role and PIN the tenant setting
    READONLY - the pin is what makes an attacker-authored ``SETTINGS`` override a
    hard 452 instead of a cross-tenant read. The analyst tier role grants the
    whole data db ``dfe.*``, so the fenced org user sees every source table
    automatically. Isolation is by the RESTRICTIVE ``_org_id`` row policy plus the
    ``USING 0`` deny policy on the non-``_org_id`` tables (dfe.otel_*, meta), NOT
    by grant scope.

    Empty ``org_ids`` is the unrestricted shape (PLATFORM analysts/operators):
    tier only, no tenant role, no pin. ``extra_roles`` compose additional grant
    roles (e.g. otel_reader) onto the tier. Quotas and settings still come from
    the tier alone.

    Two ALTERs re-run every reconcile, because ``CREATE USER IF NOT EXISTS``
    never touches an existing user: the settings ALTER tracks org_ids changes, and
    the IDENTIFIED ALTER re-asserts the password. The served secret
    (``ch/orgs/<org>`` for the pinned org user) is the single source of truth,
    so a user that was created in a different epoch than its stored secret keeps
    a stale hash and every hyperdx connect fails CH auth (code 516) until it is
    realigned. The IDENTIFIED ALTER converges the user to the stored hash on
    every run. It is a no-op when they already match.

    The role GRANT replaces the user's whole role set in one statement, so a
    demoted tier, a dropped ``extra_roles`` entry or a lifted tenant pin is
    revoked rather than left granted beside the new set. ``after`` holds it back as it does
    a :class:`FencedGrant`.

    ``pin_names`` and ``tenant_roles`` are the settings pinned and the tenant roles granted,
    by default the current one of each.
    """
    qu = quote_identifier(user)
    roles = [tier_role, *(extra_roles or [])]
    pin = tenant_pin(org_ids) if org_ids else ""
    if pin:
        roles += tenant_roles or [tenant_role()]
    granted = ", ".join(quote_identifier(role) for role in roles)
    stmts = [
        f"CREATE USER IF NOT EXISTS {qu} IDENTIFIED WITH sha256_hash BY {quote_literal(pw_hash)}",
        f"ALTER USER {qu} IDENTIFIED WITH sha256_hash BY {quote_literal(pw_hash)}",
    ]
    # Pinned before it may read, or it could set the tenant ids itself in between.
    if pin:
        value = f"{quote_literal(pin)} READONLY"
        settings = ", ".join(f"{name} = {value}" for name in pin_names or [tenant_setting()])
        pinned = f"ALTER USER {qu} SETTINGS {settings}, {_QUERY_LOG_HELD}"
        stmts.append(pinned)
        after = [*after, pinned]
    sql = f"GRANT {granted} TO {qu} WITH REPLACE OPTION"
    if pin:
        grant = TenantGrant(sql, after=after, user=user, pin=pin)
    else:
        grant = FencedGrant(sql, after=after)
    stmts.append(grant)
    if not pin:
        # It lifts a former pin, so it waits until the grant has taken the tenant role away.
        stmts.append(FencedGrant(f"ALTER USER {qu} SETTINGS {_QUERY_LOG_HELD}", after=[grant]))
    return stmts


def render_materialise(
    orgs: list[Any], tiers: list[Any], *, keep_orgs: Collection[str] = ()
) -> list[str]:
    """DML projecting the gitops SoT into the read-only CH meta tables (spec 9).

    The two tables are declared in dfe-schemas and created by the engine's schema
    phase, which is the only path that issues DDL. What is left here is the
    PROJECTION: each reconcile INSERTs every current org and tier, then deletes the
    rows whose name is no longer configured, so removed orgs and tiers drop out.

    The inserts come first so a run stopped part way leaves the previous rows. The
    tables are ``ReplacingMergeTree(updated_at)``, so a re-inserted name keeps its
    newest row once parts merge, and a reader wanting the merged view uses ``FINAL``.

    ``keep_orgs`` names orgs whose files do not load, whose rows stay as they were.

    A literal CREATE here would pin ``ReplacingMergeTree(updated)`` with no
    ``ON CLUSTER``, and on a cluster the tables would land on whichever replica
    the connection reached.
    """
    database, orgs_name, tiers_name = meta_projection()
    orgs_table = f"{database}.{orgs_name}"
    tiers_table = f"{database}.{tiers_name}"
    stmts: list[str] = []
    for o in orgs:
        ids = ", ".join(quote_literal(i) for i in (o.org_ids or []))
        display = getattr(o, "display_name", "") or ""
        enabled = 1 if getattr(o, "enabled", True) else 0
        stmts.append(
            f"INSERT INTO {orgs_table} (name, org_ids, display_name, enabled) VALUES "  # noqa: S608 - manifest table, every value escaped by quote_literal
            f"({quote_literal(o.name)}, [{ids}], {quote_literal(display)}, {enabled})"
        )
    for t in tiers:
        stmts.append(
            f"INSERT INTO {tiers_table} (name, kind, is_default) VALUES "  # noqa: S608 - manifest table, every value escaped by quote_literal
            f"({quote_literal(t.name)}, {quote_literal(t.kind)}, {1 if t.default else 0})"
        )
    stmts.append(_delete_unlisted(orgs_table, [*(o.name for o in orgs), *keep_orgs]))
    stmts.append(_delete_unlisted(tiers_table, [t.name for t in tiers]))
    return stmts


def _delete_unlisted(table: str, names: list[str]) -> str:
    """A mutation removing every row of ``table`` whose name is not in ``names``.

    A mutation rather than a lightweight DELETE, which waits on every replica and
    would hold the reconcile while one is down.
    """
    keep = ", ".join(quote_literal(n) for n in names)
    where = f"name NOT IN ({keep})" if names else "1"
    return f"ALTER TABLE {table} DELETE WHERE {where}"
