#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_ch_bindings_scoped.py
#  Purpose:      A scoped role's group gets its org's pinned ClickHouse user
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The CH group bindings read a role's ``scoped`` flag from the role definitions.

A system group holding only scoped roles is a tenant group: its ClickHouse user
is pinned to its org's tenant ids rather than reading every org. A role the
definitions do not declare grants nothing, so it unfences nothing either.
"""

from types import SimpleNamespace

import pytest
from scalo.logger import logger

from dfe_engine.auth.groups import GroupStore
from dfe_engine.auth.roles import RoleConfig, RoleDefinition
from dfe_engine.clickhouse.role_catalogue import tenant_setting
from dfe_engine.governance.ch.bindings import derive_group_bindings
from dfe_engine.governance.ch.bootstrap import reconcile_from_stores
from dfe_engine.governance.ch.models import group_user_name
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import QueryViewSettings, SecretsSettings

TENANT = RoleDefinition(description="a tenant's viewer", permissions=["query:execute"], scoped=True)


def _definitions(**roles: RoleDefinition) -> RoleConfig:
    return RoleConfig({**RoleConfig.load_builtin().roles, **roles})


def _org(name: str, ids: list[str]) -> SimpleNamespace:
    return SimpleNamespace(name=name, org_ids=ids)


def _group(name: str, roles: list[str], org_ids: list[str]) -> SimpleNamespace:
    return SimpleNamespace(name=name, scope_org="", org_ids=org_ids, roles=roles)


class _AdminClient:
    """Records executed DDL. Every discovery query returns no rows."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        return SimpleNamespace(result_rows=[])

    def command(self, stmt: str) -> None:
        self.executed.append(stmt)


def _orgs(bindings) -> dict[str, str]:
    return {binding.group: binding.org for binding in bindings}


def test_a_system_group_holding_a_scoped_role_is_pinned_to_its_org():
    bindings = derive_group_bindings(
        [_group("tenants", ["tenant_viewer"], ["acme"])],
        [_org("acme", ["t-acme"])],
        role_config=_definitions(tenant_viewer=TENANT),
    )

    assert _orgs(bindings) == {"tenants": "acme"}


def test_the_same_role_unscoped_reads_every_org():
    unscoped = TENANT.model_copy(update={"scoped": False})
    bindings = derive_group_bindings(
        [_group("platform", ["tenant_viewer"], ["acme"])],
        [_org("acme", ["t-acme"])],
        role_config=_definitions(tenant_viewer=unscoped),
    )

    assert _orgs(bindings) == {"platform": ""}


def test_a_scoped_role_beside_org_viewer_keeps_the_pin():
    bindings = derive_group_bindings(
        [_group("tenants", ["org_viewer", "tenant_viewer"], ["acme"])],
        [_org("acme", ["t-acme"])],
        role_config=_definitions(tenant_viewer=TENANT),
    )

    assert _orgs(bindings) == {"tenants": "acme"}


def test_a_platform_role_beside_a_scoped_one_still_reads_every_org():
    bindings = derive_group_bindings(
        [_group("mixed", ["tenant_viewer", "data_analyst"], ["acme"])],
        [_org("acme", ["t-acme"])],
        role_config=_definitions(tenant_viewer=TENANT),
    )

    assert _orgs(bindings) == {"mixed": ""}


def test_a_role_the_definitions_do_not_declare_does_not_unfence_the_group():
    bindings = derive_group_bindings(
        [_group("typo", ["data_anlayst"], ["acme"])],
        [_org("acme", ["t-acme"])],
        role_config=RoleConfig.load_builtin(),
    )

    assert _orgs(bindings) == {"typo": "acme"}


def test_the_reconcile_pins_a_scoped_groups_user_to_its_orgs_tenant_ids(tmp_path):
    client = _AdminClient()
    group = _group("tenants", ["tenant_viewer"], ["acme"])

    reconcile_from_stores(
        client,
        settings=SimpleNamespace(
            secrets=SecretsSettings(provider="file", path=str(tmp_path)),
            query_views=QueryViewSettings(),
        ),
        org_registry=SimpleNamespace(
            snapshot=lambda: ([_org("acme", ["t-acme-1", "t-acme-2"])], frozenset())
        ),
        group_store=SimpleNamespace(snapshot=lambda: ([group], frozenset())),
        role_config=_definitions(tenant_viewer=TENANT),
    )

    user = group_user_name("tenants")
    pins = [stmt for stmt in client.executed if user in stmt and tenant_setting() in stmt]
    assert len(pins) == 1
    assert pins[0].endswith("= 't-acme-1,t-acme-2' READONLY")


_SHARING = "display_name: ''\norg_ids: [t1]\nenabled: true\ncreated_at: ''\nupdated_at: ''\n"
_BETA = _SHARING.replace("t1", "beta")


@pytest.mark.parametrize(
    ("files", "user", "pin", "kept"),
    [
        pytest.param({"orgs/acme": "{"}, "dfe_org_acme", "t1", True, id="unreadable-org"),
        pytest.param(
            {"orgs/acme": "{", "groups/soc": "org_ids: [acme]\n"},
            "dfe_grp_soc",
            "t1",
            True,
            id="group-of-an-unreadable-org",
        ),
        pytest.param(
            {"orgs/acme": "{", "groups/soc": "org_ids: [t1]\n"},
            "dfe_grp_soc",
            "t1",
            True,
            id="group-claiming-an-unreadable-orgs-tenant-id",
        ),
        pytest.param(
            {"orgs/acme": "{", "groups/soc": "roles: [org_viewer]\norg_ids: [acme]\n"},
            "dfe_grp_soc",
            None,
            False,
            id="group-demoted-from-a-platform-role",
        ),
        pytest.param(
            {"orgs/acme": "{", "groups/soc": "org_ids: [acme]\n"},
            "dfe_grp_soc",
            "t2",
            False,
            id="group-moved-from-another-org",
        ),
        pytest.param(
            {"orgs/acme": "{", "groups/soc": "org_ids: [nope]\n"},
            "dfe_grp_soc",
            "t1",
            False,
            id="group-claiming-an-unregistered-org",
        ),
        pytest.param(
            {"orgs/acme": "{", "orgs/beta": _BETA, "groups/soc": "org_ids: [acme, beta]\n"},
            "dfe_grp_soc",
            "t1",
            False,
            id="group-claiming-a-readable-org-too",
        ),
        *(
            pytest.param(
                {
                    "orgs/acme": _SHARING,
                    "orgs/beta": "{",
                    "groups/soc": "org_ids: [acme, nope]\n",
                    **more,
                },
                "dfe_grp_soc",
                pin,
                kept,
                id=f"group-of-a-readable-org-{case}",
            )
            for case, more, pin, kept in [
                ("pinned-to-it", {}, "t1", True),
                ("pinned-to-an-id-it-dropped", {}, "t1,t2", False),
                ("sharing-its-tenant-id", {"orgs/gamma": _SHARING}, "t1", False),
            ]
        ),
        pytest.param({"groups/soc": "{"}, "dfe_grp_soc", None, True, id="unreadable-group"),
        pytest.param({}, "dfe_grp_soc", "t1", False, id="deleted-group"),
        pytest.param(
            {"orgs/acme": _SHARING, "orgs/beta": _SHARING},
            "dfe_org_acme",
            "t1",
            False,
            id="orgs-sharing-a-tenant-id",
        ),
        pytest.param(
            {"orgs/acme": _SHARING, "orgs/beta": _SHARING, "groups/soc": "org_ids: [acme]\n"},
            "dfe_grp_soc",
            "t1",
            False,
            id="group-of-orgs-sharing-a-tenant-id",
        ),
    ],
)
def test_a_file_that_cannot_be_read_keeps_its_user(tmp_path, monkeypatch, files, user, pin, kept):
    monkeypatch.setattr("dfe_engine.governance.ch.bindings._reported", {})
    logged: list[str] = []

    class _HasUser(_AdminClient):
        def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
            if "SELECT user_name, value FROM system.settings_profile_elements" in sql:
                pins = {"dfe_org_acme": "t1", user: pin}
                return SimpleNamespace(result_rows=[(u, f"'{p}'") for u, p in pins.items() if p])
            if "system.users" in sql:
                prefix = (parameters or {}).get("prefix", "dfe_org_")
                return SimpleNamespace(result_rows=[(user,)] if user.startswith(prefix) else [])
            return super().query(sql, parameters)

    for directory in ("orgs", "groups", "secrets"):
        (tmp_path / directory).mkdir()
    for name, content in files.items():
        (tmp_path / f"{name}.yaml").write_text(content)
    _, kind, name = user.split("_")
    secret = f"ch/{'orgs' if kind == 'org' else 'groups'}/{name}"
    secrets = SecretsSettings(provider="file", path=str(tmp_path / "secrets"))
    store = build_secrets(secrets)
    store.put(secret, "old-password")
    client = _HasUser()
    sink = logger.add(lambda line: logged.append(line.record["message"]), level="ERROR")

    try:
        reconcile_from_stores(
            client,
            settings=SimpleNamespace(secrets=secrets, query_views=QueryViewSettings()),
            org_registry=OrgRegistry(tmp_path / "orgs"),
            group_store=GroupStore(tmp_path / "groups"),
        )
    finally:
        logger.remove(sink)

    # Only a loaded group claiming an org is reported with what becomes of its user.
    claims = "orgs/acme" in files and files.get("groups/soc", "{") != "{"
    outcome = "left as it is" if kept else "dropped"
    reported = [line.partition("any CH user it has is ")[2] for line in logged]
    assert [said for said in reported if said] == ([outcome] if claims else [])

    assert (f"DROP USER IF EXISTS `{user}`" in client.executed) is not kept
    # A sharing org's secret stays until its file stops claiming the id.
    assert store.exists(secret) is (kept or (kind == "org" and "orgs/beta" in files))
