"""What stops an org delete before it changes anything, and an org doc that doesn't load."""

import pytest

from dfe_engine.auth.accounts import AccountStore
from dfe_engine.auth.groups import GroupStore
from dfe_engine.auth.protected_accounts import ProtectedAccountError
from dfe_engine.gitops.repo import GitopsUnavailableError
from dfe_engine.orgs.bound_records import (
    DamagedRecordFileError,
    OrgStores,
    clear_earlier_org,
    refuse_protected_accounts,
)
from dfe_engine.orgs.home import PLAIN_FILE, HomeOrgStore
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.registry import OrgRegistry, UnreadableOrgError
from dfe_engine.orgs.role_groups import OrgRecordsLeftError, ensure_org_role_groups
from dfe_engine.orgs.tenancy import Tenancy

BAD_LINE = b"a: [\n"


@pytest.fixture
def registry(tmp_path) -> OrgRegistry:
    """One org, beta, with the tenant id beta-1."""
    registry = OrgRegistry(tmp_path / "orgs")
    registry.create("beta", org_ids=["beta-1"])
    return registry


def test_a_your_org_doc_with_an_unhashable_key_reads_as_unreadable(tmp_path):
    path = tmp_path / PLAIN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("? [[a]]\n: b\n", encoding="utf-8")

    with pytest.raises(ValueError, match="can't be read"):
        HomeOrgStore(config_dir=tmp_path, crud=None).get()


def test_an_org_a_recovery_account_is_bound_to_is_refused(tmp_path):
    accounts = AccountStore(tmp_path / "accounts", admin_name="admin")
    accounts.create("admin", "s3cret-Pw", allow_protected=True, org="acme")
    accounts.create("ana", "s3cret-Pw", org="globex")
    stores = OrgStores(
        groups=GroupStore(tmp_path / "groups"),
        keys=None,
        accounts=accounts,
        providers=None,
        secrets=None,
    )

    with pytest.raises(ProtectedAccountError):
        refuse_protected_accounts(stores, "acme")
    refuse_protected_accounts(stores, "globex")


@pytest.mark.parametrize(
    ("damage", "name", "org_ids", "refused"),
    [
        (lambda whole: whole + BAD_LINE, "gamma", None, False),
        (lambda whole: whole + BAD_LINE, "gamma", ["beta-1"], True),
        (lambda whole: whole + BAD_LINE, "gamma", ["beta"], True),
        (lambda whole: whole[: whole.index(b"org_ids")], "gamma", None, True),
        (lambda whole: whole[:-4], "gamma", None, True),
        (lambda _: b"", "gamma", None, True),
        (lambda _: b"\xff\xfe", "gamma", None, True),
    ],
    ids=["names-neither", "its-id", "its-name", "cut-short", "cut-in-a-line", "empty", "binary"],
)
def test_an_org_is_refused_only_where_a_damaged_file_may_hold_its_names(
    registry, tmp_path, damage, name, org_ids, refused
):
    registry.create("delta")
    path = tmp_path / "orgs" / "beta.yaml"
    path.write_bytes(damage(path.read_bytes()))

    for write in (
        lambda: registry.create(name, org_ids=org_ids),
        lambda: registry.update("delta", org_ids=org_ids or [name + "-2"]),
    ):
        if refused:
            with pytest.raises(UnreadableOrgError, match=r"beta\.yaml"):
                write()
        else:
            write()

    assert (registry.get(name) is None) is refused


@pytest.mark.parametrize(
    "damage",
    [lambda whole: whole + BAD_LINE, lambda whole: whole[: whole.index(b"default_org")]],
    ids=["bad-line", "cut-short"],
)
def test_a_damaged_credential_file_stops_the_org_it_may_name(registry, tmp_path, damage):
    registry.ingest_credentials.put(
        IngestCredential(
            name="agents", org="beta", orgs=["beta"], default_org="beta", listeners=["http"]
        )
    )
    path = tmp_path / "orgs" / "ingest-credentials" / "agents.yaml"
    path.write_bytes(damage(path.read_bytes()))
    stores = OrgStores(groups=GroupStore(tmp_path / "groups"), registry=registry)
    whole = b"default_org" in path.read_bytes()

    with pytest.raises(DamagedRecordFileError, match="agents"):
        clear_earlier_org(actor="test", org="beta", stores=stores)
    if whole:
        assert clear_earlier_org(actor="test", org="gamma", stores=stores)
    else:
        with pytest.raises(DamagedRecordFileError, match="agents"):
            clear_earlier_org(actor="test", org="gamma", stores=stores)


def test_a_damaged_viewers_group_leaves_the_admins_group(tmp_path):
    groups = GroupStore(tmp_path / "groups")
    ensure_org_role_groups(group_store=groups, org="acme")
    (tmp_path / "groups" / "acme-viewers.yaml").write_bytes(BAD_LINE)

    with pytest.raises(OrgRecordsLeftError):
        clear_earlier_org(actor="test", org="acme", stores=OrgStores(groups=groups))

    assert groups.get("acme-admins") is not None


def test_your_org_is_the_one_last_read_while_the_deploy_repo_is_out_of_reach(
    registry, tmp_path, monkeypatch
):
    registry.home = HomeOrgStore(config_dir=tmp_path, crud=None)
    registry.home.set(name="beta", actor="test")
    assert Tenancy.read(registry).home == "beta"

    def away():
        raise GitopsUnavailableError("the deploy repo is not cloned yet")

    monkeypatch.setattr(registry, "home_name", away)

    assert Tenancy.read(registry).home == "beta"
