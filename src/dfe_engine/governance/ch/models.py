#  Project:      dfe-engine
#  File:         governance/ch/models.py
#  Purpose:      Config models for CH quota tiers, service roles, group bindings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Config models for the ClickHouse RBAC machinery (gitcrud, versioned).

A TIER is "how much you can consume + what you can do" (grants + settings profile
+ quota). A SERVICE ROLE is a fixed identity (loader, query_reader, hunt_runner,
otel_writer, otel_reader). A GROUP BINDING ties an RBAC group's CH user to one
tier axis + at most one org axis. The tenant axis is one SHARED role plus a
per-user pinned setting. per-org users are derived from the Org registry by the
reconciler.

The seed CATALOGUE -- the tiers, the service roles, the tenant axis, the
system-table grant lists and the naming rules -- is data in dfe-schemas
(``roles/clickhouse.yaml``) and is read from there. The models here are the shape
an operator's own governed-ops edits take.

CH object naming (spec 5.1): a tier ``analyst_tier_2`` yields role
``dfe_analyst_tier_2_role``, profile ``dfe_analyst_tier_2_profile``, quota
``dfe_analyst_tier_2_quota``, from the naming rules the catalogue declares.
"""

import re
from collections.abc import Collection
from typing import Annotated, Any

from dfe_schemas.loader import SchemaError
from dfe_schemas.render import Renderer
from pydantic import AfterValidator, BaseModel, Field

from dfe_engine.clickhouse.role_catalogue import catalogue


def _naming(key: str) -> str:
    return str(catalogue()["naming"][key])


# ---- Data-scoping databases + grants (tenant isolation, spec 5.2) ----------
#
# Seed values an operator can edit. They name no database: see database_placeholder.


def database_placeholder() -> str:
    """Placeholder for THE DFE database, resolved at reconcile time.

    Every table DFE writes lives in one database - the landing table, per-source
    tables, hunt output, the OTel telemetry tables and the engine's own state.
    Splitting them by purpose bought nothing: ClickHouse GRANT has no table-name
    wildcard, so a split only multiplies db-wide grants, and isolation is by ROW
    POLICY either way.

    The NAME is never written here. This layer is pure config with no runtime
    settings, so a literal would silently ignore a deployment that sets
    ``DFE_ENGINE_CLICKHOUSE_DATA_DATABASE`` and grant on a database it does not have. The
    reconciler substitutes ``clickhouse.effective_data_database`` (see
    ``resolve_grant_databases``).
    """
    return str(catalogue()["database_placeholder"])


# ClickHouse's own introspection tables, granted to the platform reader so the
# pre-canned ClickHouse dashboards (and an operator writing ad-hoc SQL) can ask
# the server about itself. Named one by one rather than `system.*`: a tenant must
# never reach these, and an explicit list is what the rest of the model does.
#
# `merge('system', '^metric_log')` SKIPS a table the user cannot read, so a
# ClickHouse upgrade that rotates metric_log to metric_log_0 drops the older
# history out of the charts until that name is added to the catalogue.
def system_introspection_grants() -> list[str]:
    """SELECT on each ClickHouse system table the platform reader may ask."""
    return [f"SELECT ON system.{table}" for table in catalogue()["system_introspection_tables"]]


# The only system tables a TENANT reaches. HyperDX builds its field list from
# system.columns and detects server capabilities from the other three, so a
# tenant that cannot read these renders an empty source rather than its data.
def tenant_system_grants() -> list[str]:
    """SELECT on each system table a tenant may read."""
    return [f"SELECT ON system.{table}" for table in catalogue()["tenant"]["system_tables"]]


def tenant_role() -> str:
    """The ONE shared role the tenant row policies target.

    Held by every org-pinned user and by :func:`hunt_rule_role`. A user holding it reads only
    the ``_org_id`` values named by its own pinned tenant setting. A user without it
    is targeted by no policy and reads unrestricted.
    """
    return str(catalogue()["tenant"]["role"])


# The governance projection's database and tables, by manifest id. The engine's
# schema phase creates them. The reconciler only writes rows into them.
META_DATABASE_ID = "db.meta"
META_ORGS_ID = "meta.orgs"
META_TIERS_ID = "meta.ch_tiers"


def meta_projection() -> tuple[str, str, str]:
    """``(database, orgs table, tiers table)`` as the manifest declares them."""
    from dfe_engine.schema.plan import object_names

    names = object_names(META_DATABASE_ID, META_ORGS_ID, META_TIERS_ID)
    return names[META_DATABASE_ID], names[META_ORGS_ID], names[META_TIERS_ID]


def tenant_policy_name(db: str, table: str) -> str:
    """Deterministic name for the shared tenant policy on one table."""
    return _naming("row_policy").format(database=db, table=table)


def role_name(name: str) -> str:
    """The ClickHouse role a tier or service role called *name* creates."""
    return _naming("role").format(name=name)


HUNT_RUNNER = "hunt_runner"
"""The service role the hunt runner connects as, by its catalogue name."""


def hunt_rule_role() -> str:
    """The role a hunt rule's statement runs under, a non-default role of the runner's user.

    It holds the tenant role, so the tenant row policies apply to the statement, and it
    may SELECT only the tables that carry one.
    """
    return role_name("hunt_rule")


def tenant_pin(tenant_ids: Collection[str]) -> str:
    """The :func:`~dfe_engine.clickhouse.role_catalogue.tenant_setting` value holding a read to *tenant_ids*.

    Raises:
        ValueError: When there is no id, or an id is empty or holds a comma.
    """
    if not tenant_ids:
        raise ValueError("a tenant pin needs at least one org id")
    # The pin is comma-joined, so a comma inside an id would silently split
    # into fragments that match nothing.
    bad = [i for i in tenant_ids if "," in i]
    if bad:
        raise ValueError(f"org ids must not contain commas: {bad}")
    # An empty id pins '' and matches every row whose _org_id defaulted to empty.
    if "" in tenant_ids:
        raise ValueError(f"org ids must not be empty: {list(tenant_ids)!r}")
    return ",".join(tenant_ids)


def service_user_name(name: str) -> str:
    """The user a service role called *name* mints when it mints one."""
    return _naming("service_user").format(name=name)


def default_quota_interval() -> str:
    """The interval a tier that names none takes: the one the catalogue's default analyst tier uses."""
    default = next(
        t
        for t in catalogue()["tiers"]
        if t.get("kind", "analyst") == "analyst" and t.get("default")
    )
    return str(default["quota"]["interval"])


def org_user_name(org: str) -> str:
    """The org's pinned CH user - the identity a hyperdx team connects as."""
    return _naming("org_user").format(org=org)


def group_user_name(group: str) -> str:
    """An RBAC group's CH user, when its binding names none of its own."""
    return _naming("group_user").format(group=group)


def group_user_prefix() -> str:
    """What every derived group user name starts with. The drop sweep is scoped to it."""
    return group_user_name("")


def group_of_user(user: str) -> str | None:
    """The group a derived group user name was made from, or None for any other name."""
    group = user.removeprefix(group_user_prefix())
    return group if group and group_user_name(group) == user else None


def org_of_user(user: str) -> str | None:
    """The org a pinned user name was made from, or None for any other name."""
    org = user.removeprefix(org_user_name(""))
    return org if org and org_user_name(org) == user else None


def org_secret_path(org: str) -> str:
    """Where an org's pinned CH user password lives in the engine's secrets store."""
    return f"ch/orgs/{org}"


def group_secret_path(group: str) -> str:
    """Where a group's CH user password lives in the engine's secrets store."""
    return f"ch/groups/{group}"


# ---- Config models --------------------------------------------------------

# One SELECT on one object. A comma outside a column list or a WITH GRANT OPTION never matches.
_SELECT_GRANT = re.compile(
    r"SELECT(?:\([\w`, ]+\))? ON (?:[\w-]+|`[^`]+`|\{db\})\.(?:\*|[\w-]+\*?|`[^`]+`)"
)

type _Settings = dict[str, int | dict[str, int | float | bool]]


def _valid_profile(settings: _Settings) -> _Settings:
    """Refuse a profile dfe-schemas cannot render, at edit time rather than at reconcile."""
    try:
        Renderer.profile_settings(settings)
    except SchemaError as exc:
        raise ValueError(str(exc)) from exc
    return settings


ProfileSettings = Annotated[_Settings, AfterValidator(_valid_profile)]
"""A settings profile: each setting a plain value or a dfe-schemas constraint mapping."""


class ChTier(BaseModel):
    """A quota tier: consumption envelope reconciled to profile + quota + role.

    Fully user-CRUD-able via governed-ops. The engine has NO hardcoded tier list;
    the reconciler applies whatever tiers exist in config.
    """

    name: str
    kind: str = "analyst"  # analyst | hunt (the two seeded families, extensible)
    default: bool = False  # the fallback tier FOR ITS KIND (one default per kind)
    grants: list[str] = Field(default_factory=list)  # analyst = SELECT, hunt adds INSERT
    settings: ProfileSettings = Field(default_factory=dict)  # -> CREATE SETTINGS PROFILE
    # quota -> CREATE QUOTA: an ``interval`` (str) plus per-interval maxima (ints).
    quota: dict[str, Any] = Field(default_factory=dict)

    def role(self) -> str:
        """The ClickHouse role this tier creates."""
        return role_name(self.name)

    def profile(self) -> str:
        """The settings profile this tier creates."""
        return _naming("settings_profile").format(name=self.name)

    def quota_name(self) -> str:
        """The quota this tier creates."""
        return _naming("quota").format(name=self.name)

    def has_client_key_quota(self) -> bool:
        """Whether the tier has a second quota, for the users whose client key the engine sets."""
        return self.kind == "analyst" and bool(self.quota)

    def client_key_role(self) -> str:
        """The role with no grants that puts its holder on :meth:`client_key_quota_name`."""
        return role_name(f"{self.name}_client_key")

    def client_key_quota_name(self) -> str:
        """The quota counting each client key apart."""
        return _naming("quota").format(name=f"{self.name}_client_key")

    def quota_interval(self) -> str:
        """The quota's interval, the catalogue's default analyst tier's unless set."""
        return str(self.quota.get("interval", default_quota_interval()))

    def read_only_refusal(self) -> str | None:
        """Why a group may not hold this tier, or None when ClickHouse holds the tier read only.

        It needs the ``analyst`` kind, whose databases carry the tenant policies, a
        ``readonly`` of 1 or 2 its profile sets outright, and SELECT grants alone.
        """
        if self.kind != "analyst":
            return f"tier {self.name!r} is a {self.kind} tier, and a group takes an analyst one"
        if self.settings.get("readonly") not in (1, 2):
            return f"tier {self.name!r} does not set readonly to 1 or 2"
        writes = [grant for grant in self.grants if not _SELECT_GRANT.fullmatch(grant)]
        if writes:
            return f"tier {self.name!r} grants more than SELECT: {', '.join(writes)}"
        return None

    def quota_maxima(self) -> dict[str, int]:
        """The quota's per-interval maxima (everything except ``interval``)."""
        return {k: int(v) for k, v in self.quota.items() if k != "interval"}


class ChServiceRole(BaseModel):
    """A fixed service identity (loader / query_reader / hunt_runner base).

    Not tiered. ``mint_user`` creates a CH user whose password the deployment
    provides or the engine mints through the scalo.secrets interface. Otherwise the
    role is granted to an existing identity by the reconciler.
    """

    name: str
    mint_user: bool = False
    grants: list[str] = Field(default_factory=list)
    settings: ProfileSettings = Field(default_factory=dict)

    def role(self) -> str:
        """The ClickHouse role this service role creates."""
        return role_name(self.name)

    def profile(self) -> str:
        """The settings profile this service role creates."""
        return _naming("settings_profile").format(name=self.name)

    def user(self) -> str:
        """The minted user name (used when ``mint_user`` is set)."""
        return service_user_name(self.name)

    def secret_path(self) -> str:
        """Where the minted user's password lives in the engine's secrets store."""
        return f"ch/service/{self.name}"


class GroupChBinding(BaseModel):
    """An RBAC group's CH identity, composed from the two reusable role axes.

    Inline grants/settings/quota are GONE (they moved to tiers, spec 6.4): a
    binding is just a group -> (tier, org) pointer. Empty ``tier`` resolves to the
    default analyst tier. Empty ``org`` means unrestricted (no tenant pin).
    """

    group: str
    ch_user: str = ""  # defaults to dfe_grp_{group}
    tier: str = ""  # -> dfe_{tier}_role (empty = the default analyst tier)
    org: str = ""  # -> tenant pin with that org's org_ids (empty = unrestricted)
    # Extra service-role names composed onto the tier (e.g. otel_reader).
    # Quotas and settings still come from the tier alone.
    ch_roles: list[str] = Field(default_factory=list)

    def user(self) -> str:
        """The ClickHouse user for this group, ``ch_user`` when set."""
        return self.ch_user or group_user_name(self.group)


# ---- Seeded defaults, read from the dfe-schemas catalogue ------------------
#
# The tiers, their memory and timeout envelopes, their quotas and the service
# roles are DATA in ``roles/clickhouse.yaml``. Operators edit, delete and extend
# them as ordinary governed-ops edits. Seeding skips any file that already
# exists, so an edit is never clobbered.


def _tier(entry: dict[str, Any]) -> ChTier:
    return ChTier(
        name=entry["name"],
        kind=entry.get("kind", "analyst"),
        default=bool(entry.get("default", False)),
        grants=list(entry.get("grants") or []),
        settings=dict(entry.get("settings") or {}),
        quota=dict(entry.get("quota") or {}),
    )


def _service_role(entry: dict[str, Any]) -> ChServiceRole:
    """One service role. ``system_introspection`` expands to the declared grant list."""
    grants = list(entry.get("grants") or [])
    if entry.get("system_introspection"):
        grants += system_introspection_grants()
    return ChServiceRole(
        name=entry["name"],
        mint_user=bool(entry.get("mint_user", False)),
        grants=grants,
        settings=dict(entry.get("settings") or {}),
    )


def default_tiers() -> list[ChTier]:
    """The seeded tiers."""
    return [_tier(entry) for entry in catalogue()["tiers"]]


def default_service_roles() -> list[ChServiceRole]:
    """The seeded service identities (spec 5.3), single rather than tiered."""
    return [_service_role(entry) for entry in catalogue()["service_roles"]]
