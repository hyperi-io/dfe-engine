#  Project:      dfe-engine
#  File:         tests/unit/test_orgs/test_ingest_credentials.py
#  Purpose:      The ingest credential store, its tokens and the bindings compiled from it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Ingest credentials: stored beside the orgs, tokens in the secrets backend, bound as tenant ids."""

import errno
import fcntl
import os
from contextlib import nullcontext

import pytest
from scalo.logger import logger

from dfe_engine.orgs.credential_lock import CredentialLock, CredentialLockError
from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    CredentialIdTakenError,
    IngestCredential,
    RelayForwardError,
    SiteForwardedError,
)
from dfe_engine.orgs.ingest_tokens import (
    accepted_credentials,
    bearer_entries,
    bearer_secret_path,
    bearer_secret_source,
    credential_secret_path,
    drop_token,
    mint_token,
    new_token_id,
    store_token,
    sync_bearer_tokens,
)
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.registry import OrgBoundError, OrgRegistry
from dfe_engine.orgs.tenancy import Tenancy, compile_ingest_bindings
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import SecretsSettings
from tests.support.present import present
from tests.support.receiver_contract import mount_receiver


def _credential(name: str = "acme-agents", org: str = "acme", **fields) -> IngestCredential:
    return IngestCredential.model_validate(
        {
            "name": name,
            "org": org,
            "orgs": fields.pop("orgs", [org]),
            "default_org": fields.pop("default_org", org),
            "listeners": fields.pop("listeners", ["http"]),
            **fields,
        }
    )


def _site(name: str, *writes: tuple[str, list[str]], forwards=(), org="default", **fields):
    """A relay credential that writes each (org, sources) and forwards those sites."""
    return IngestCredential.model_validate(
        {
            "name": name,
            "org": org,
            "listeners": ["http"],
            "relay": {
                "writes": [{"org": to, "sources": sources} for to, sources in writes],
                "forwards": list(forwards),
            },
            **fields,
        }
    )


@pytest.fixture
def registry(tmp_path) -> OrgRegistry:
    registry = OrgRegistry(tmp_path / "orgs")
    registry.create("default", display_name="Default", org_ids=["default"])
    registry.create("acme", org_ids=["acme-prod", "acme-dev"])
    registry.create("beta")
    return registry


@pytest.fixture
def secrets(tmp_path):
    return build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))


class TestStore:
    def test_a_credential_round_trips_without_its_id_in_the_body(self, registry):
        credential = _credential(orgs=["acme", "beta"], listeners=["http", "otlp"])
        registry.ingest_credentials.put(credential)

        assert registry.ingest_credentials.get("acme-agents") == credential
        stored = (registry._dir / "ingest-credentials" / "acme-agents.yaml").read_text(
            encoding="utf-8"
        )
        assert "name:" not in stored

    def test_the_credentials_are_not_read_as_orgs(self, registry):
        registry.ingest_credentials.put(_credential())

        assert {org.name for org in registry.list()} == {"default", "acme", "beta"}

    @pytest.mark.parametrize("how", ["damaged", "empty", "dangling link"])
    def test_a_file_that_does_not_load_is_skipped_and_named_once(self, registry, how):
        store = registry.ingest_credentials
        store.put(_credential())
        store.put(_credential("beta-agents", "beta"))
        path = store._dir / "acme-agents.yaml"
        path.unlink()
        if how == "dangling link":
            path.symlink_to(path.with_name("gone"))
        else:
            path.write_text("a: [" if how == "damaged" else "", encoding="utf-8")
        lines: list[str] = []
        sink = logger.add(lines.append, level="ERROR", format="{message} {extra}")

        tenancy, again = Tenancy.read(registry), Tenancy.read(registry)
        logger.remove(sink)

        assert [c.name for c in tenancy.credentials] == ["beta-agents"]
        assert tenancy.unreadable_credentials == again.unreadable_credentials == {"acme-agents"}
        assert len([line for line in lines if "acme-agents.yaml" in line]) == 1

    @pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory of any mode")
    def test_a_directory_that_cannot_be_listed_is_not_read_as_empty(self, registry):
        store = registry.ingest_credentials
        store.put(_credential())
        store._dir.chmod(0o300)
        try:
            with pytest.raises(PermissionError):
                store.list()
        finally:
            store._dir.chmod(0o700)

    def test_a_timeout_names_what_the_lock_guards(self, tmp_path):
        path = tmp_path / ".lock"
        holder = CredentialLock(path)
        waiter = CredentialLock(path, timeout_seconds=0.1, guards="the API keys")

        with holder, pytest.raises(CredentialLockError) as refused, waiter:
            pass

        assert refused.value.guards == "the API keys"

    def test_an_id_another_org_holds_is_refused(self, registry):
        registry.ingest_credentials.put(_credential())

        with pytest.raises(CredentialIdTakenError, match="unique across every org"):
            registry.ingest_credentials.put(_credential(org="beta"))

    def test_owned_and_binding_are_told_apart(self, registry):
        registry.ingest_credentials.put(_credential(orgs=["acme", "beta"]))
        registry.ingest_credentials.put(_credential("beta-hec", org="beta"))

        registry.ingest_credentials.put(_site("north", ("beta", ["dns"])))
        registry.ingest_credentials.put(_site("south", ("beta", ["dns"]), org="beta"))

        assert [c.name for c in registry.ingest_credentials.owned_by("beta")] == [
            "beta-hec",
            "south",
        ]
        assert [c.name for c in registry.ingest_credentials.binding("beta")] == [
            "acme-agents",
            "north",
        ]

    @pytest.mark.parametrize("bad", ["", "acme:prod", "-acme", "a" * 129])
    def test_an_id_the_receiver_could_not_key_is_refused(self, bad):
        # A ':' would split the <id>:<token> entry the receiver reads.
        with pytest.raises(ValueError):
            _credential(bad)

    def test_a_credential_names_at_least_one_org_and_one_listener(self):
        with pytest.raises(ValueError):
            _credential(orgs=[])
        with pytest.raises(ValueError):
            _credential(listeners=[])

    def test_every_write_reaches_the_org_listeners(self, registry):
        heard: list[str] = []
        registry.on_change(lambda: heard.append("changed"))

        registry.ingest_credentials.put(_credential())
        registry.ingest_credentials.delete("acme-agents")

        assert heard == ["changed", "changed"]

    def test_a_refused_write_closes_no_listener(self, registry):
        def refuse() -> None:
            raise RelayForwardError("'gone' is not a relay credential")

        with pytest.raises(RelayForwardError):
            registry.ingest_credentials.put(_credential(), admit=refuse)

        assert not registry.token_listeners.get()
        assert registry.ingest_credentials.put(_credential()) == {"http"}


class TestRelay:
    """A remote site's credential: what it may name, what it renders to, and its token."""

    @pytest.fixture(autouse=True)
    def _a_receiver_that_reads_one(self, monkeypatch, tmp_path) -> None:
        mount_receiver(monkeypatch, tmp_path / "contract", "read")

    def test_a_site_round_trips_and_names_every_org_it_writes_to(self, registry):
        site = _site("north", ("acme", ["dns"]), ("beta", ["proxy"]))
        registry.ingest_credentials.put(site)

        assert registry.ingest_credentials.get("north") == site
        assert site.named_orgs() == {"default", "acme", "beta"}

    def test_the_block_adds_nothing_to_a_plain_credential_s_content(self):
        assert _credential().content() == {
            "name": "acme-agents",
            "org": "acme",
            "orgs": ["acme"],
            "default_org": "acme",
            "listeners": ["http"],
        }

    @pytest.mark.parametrize(
        ("fields", "told"),
        [
            ({"orgs": ["acme"]}, "no orgs, default_org or wec"),
            ({"default_org": "acme"}, "no orgs, default_org or wec"),
            ({"relay": None}, "or a relay block"),
            ({"relay": {}}, "needs an org to write to"),
            ({"relay": {"writes": [{"org": "acme", "sources": []}]}}, "at least 1 item"),
            ({"relay": {"writes": [{"org": "", "sources": ["dns"]}]}}, "at least 1 character"),
            (
                {"relay": {"writes": [{"org": "acme", "sources": ["dns", "dns"]}]}},
                "listed twice: acme/dns",
            ),
            (
                {"relay": {"writes": [{"org": "acme", "sources": ["dns"]}] * 2}},
                "listed twice: acme/dns",
            ),
            ({"relay": {"forwards": ["south", "south"]}}, "listed twice: south"),
            ({"listeners": ["splunk_hec"]}, "takes no splunk_hec listener"),
            ({"listeners": ["http", "otlp", "grpc"]}, "takes no grpc listener"),
        ],
    )
    def test_a_block_the_receiver_could_not_use_is_refused(self, fields, told):
        with pytest.raises(ValueError, match=told):
            _site("north", ("acme", ["dns"]), **fields)

    @pytest.mark.parametrize(
        ("forwards", "told"),
        [
            (["north"], "own site"),
            (["gone"], "'gone' is not a relay credential"),
            (["acme-agents"], "'acme-agents' is not a relay credential"),
            (["far"], "'far' forwards back to 'north'"),
        ],
    )
    def test_a_forward_to_no_other_site_or_round_a_loop_is_refused(self, registry, forwards, told):
        store = registry.ingest_credentials
        store.put(_credential())
        store.put(_site("north", ("acme", ["dns"])))
        store.put(_site("south", forwards=["north"]))
        store.put(_site("far", forwards=["south"]))
        store.put(_site("east", ("beta", ["dns"])))

        store.check_forwards(_site("north", forwards=["east"]))
        with pytest.raises(RelayForwardError, match=told):
            store.check_forwards(_site("north", forwards=["east", *forwards]))

    def test_a_tenant_id_listed_twice_is_written_once(self):
        acme = Org(name="acme", org_ids=["acme-prod", "acme-prod"])
        tenancy = Tenancy(
            orgs=(acme,), credentials=(_site("north", ("acme", ["dns"]), org="acme"),)
        )

        [written] = tenancy.relay_blocks()["north"]["writes"]

        assert written["org"] == "acme-prod"

    def test_two_edits_during_one_read_never_show_a_loop(self, registry, monkeypatch):
        store = registry.ingest_credentials
        store.put(_site("north", ("acme", ["dns"])))
        store.put(_site("south", ("acme", ["dns"])))
        store.put(_site("north", forwards=["south"]))
        real = store._read
        read: list[str] = []

        def then_turned_round(path):
            credential = real(path)
            read.append(credential.name)
            if len(read) == 1:
                store.put(_site("north", ("acme", ["dns"])))
                store.put(_site("south", forwards=["north"]))
            return credential

        monkeypatch.setattr(store, "_read", then_turned_round)

        tenancy = Tenancy.read(registry)

        forwards = {c.name: present(c.relay).forwards for c in tenancy.credentials}
        assert forwards == {"north": [], "south": ["north"]}

    def test_a_credential_deleted_as_they_are_listed_is_left_out(self, registry, monkeypatch):
        store = registry.ingest_credentials
        for name in ("north", "south"):
            store.put(_site(name, ("acme", ["dns"])))
        real = store._read

        def then_deleted(path):
            monkeypatch.setattr(store, "_read", real)
            credential = real(path)
            store.delete("south")
            return credential

        monkeypatch.setattr(store, "_read", then_deleted)

        assert [c.name for c in Tenancy.read(registry).credentials] == ["north"]

    def test_the_delete_lock_works_on_a_shared_directory(self, registry, monkeypatch):
        real = fcntl.flock

        def as_nfs(file, operation):
            mode = fcntl.fcntl(file, fcntl.F_GETFL) & os.O_ACCMODE
            unfit = os.O_WRONLY if operation & fcntl.LOCK_SH else os.O_RDONLY
            if mode == unfit:
                raise OSError(errno.EBADF, "the lock needs another open mode")
            real(file, operation)

        monkeypatch.setattr(fcntl, "flock", as_nfs)

        with registry.deleting("acme"), registry.deleting("acme"):
            assert registry.being_deleted("acme")
        assert not registry.being_deleted("acme")

    def test_a_site_another_forwards_to_is_kept(self, registry):
        store = registry.ingest_credentials
        store.put(_site("north", ("acme", ["dns"]), org="acme"))
        store.put(_site("south", forwards=["north"], org="beta"))

        with pytest.raises(SiteForwardedError, match="by 'south'"):
            store.delete("north", admit=lambda: store.refuse_forwarded("north"))
        with pytest.raises(OrgBoundError, match="owns sites another org's site forwards to: north"):
            registry.delete("acme")
        assert store.get("north") is not None

        store.delete("south", admit=lambda: store.refuse_forwarded("south"))
        registry.delete("acme")
        assert store.get("north") is None

    @pytest.mark.parametrize(
        ("torn", "kept"),
        [
            pytest.param("a: [", True, id="does-not-parse"),
            pytest.param("", True, id="empty"),
            pytest.param("relay: {forwards: [north]}", True, id="forwards-to-it"),
            pytest.param("relay: {forwards: [south]}", False, id="forwards-elsewhere"),
            pytest.param("org: acme", True, id="no-relay"),
            pytest.param("relay: {forwards: []}", False, id="forwards-nowhere"),
            pytest.param("relay: {writes: []}", True, id="cut-before-forwards"),
            pytest.param("relay: {forwads: [north]}", True, id="misspelt-forwards"),
            pytest.param("orgs: [acme]", False, id="ordinary"),
            pytest.param("wec: {names: [a]}", False, id="windows"),
        ],
    )
    def test_a_site_is_kept_only_while_a_torn_file_could_forward_to_it(self, registry, torn, kept):
        store = registry.ingest_credentials
        store.put(_site("north", ("acme", ["dns"])))
        (store._dir / "torn.yaml").write_text(torn, encoding="utf-8")

        refused = pytest.raises(SiteForwardedError, match=r"ingest-credentials/torn\.yaml")
        with refused if kept else nullcontext():
            store.delete("north", admit=lambda: store.refuse_forwarded("north"))

        assert (store.get("north") is not None) is kept

    @pytest.mark.parametrize(
        ("held", "forwards", "told"),
        [
            pytest.param([], ["east"], "", id="clear-of-it"),
            pytest.param(["torn"], ["torn", "east"], "", id="keeps-a-forward-to-it"),
            pytest.param(["via"], ["via"], "", id="keeps-a-forward-through-it"),
            pytest.param([], ["torn"], "'torn' can't be checked", id="adds-one-to-it"),
            pytest.param([], ["via"], "'via' can't be checked", id="adds-one-through-it"),
        ],
    )
    def test_a_site_write_is_refused_only_for_a_forward_it_can_t_follow(
        self, registry, held, forwards, told
    ):
        store = registry.ingest_credentials
        for name in ("torn", "east"):
            store.put(_site(name, ("acme", ["dns"])))
        store.put(_site("via", forwards=["torn"]))
        store.put(_site("north", ("acme", ["dns"]), forwards=held))
        (store._dir / "torn.yaml").write_text("a: [", encoding="utf-8")

        refused = pytest.raises(RelayForwardError, match=told or None)
        with refused if told else nullcontext():
            store.check_forwards(_site("north", forwards=forwards))

    def test_a_torn_file_stops_an_org_delete_and_not_its_token_revoke(self, registry):
        revoked: list[object] = []
        registry.on_revoke(revoked.append)
        (registry.ingest_credentials._dir / "torn.yaml").write_text("a: [", encoding="utf-8")

        registry.update("beta", enabled=False)
        with pytest.raises(OrgBoundError, match=r"ingest-credentials/torn\.yaml"):
            registry.delete("beta")

        assert revoked
        assert registry.get("beta") is not None

    def test_the_whole_block_and_token_file(self, registry, secrets):
        sites = [
            _site("north", ("acme", ["dns", "proxy"]), ("beta", ["dns"])),
            _site("south", ("beta", ["proxy"]), forwards=["north"]),
        ]
        for site in [*sites, _credential()]:
            registry.ingest_credentials.put(site)
            store_token(secrets, site, f"token-{site.name}")
        tenancy = Tenancy.read(registry)

        assert compile_ingest_bindings(tenancy) == {
            "credentials": {
                "acme-agents": {"orgs": ["acme-prod", "acme-dev"], "default_org": "acme-prod"},
                "north": {
                    "relay": {
                        "writes": [
                            {"org": "acme-prod", "sources": ["dns", "proxy"]},
                            {"org": "acme-dev", "sources": ["dns", "proxy"]},
                            {"org": "beta", "sources": ["dns"]},
                        ],
                        "forwards": [],
                    }
                },
                "south": {
                    "relay": {
                        "writes": [{"org": "beta", "sources": ["proxy"]}],
                        "forwards": ["north"],
                    }
                },
            }
        }
        assert bearer_entries(accepted_credentials(tenancy), secrets)["http"] == (
            "acme-agents:token-acme-agents\nnorth:token-north\nsouth:token-south\n"
        )

    def test_each_live_token_has_a_line_until_the_site_goes(self, registry, secrets):
        first = _site("north", ("acme", ["dns"]), org="acme", token_id="aa")
        both = first.model_copy(update={"token_id": "bb", "previous_token_id": "aa"})
        store_token(secrets, first, "token-old")
        store_token(secrets, both, "token-new")
        registry.ingest_credentials.put(both)

        def lines() -> str:
            return bearer_entries(accepted_credentials(Tenancy.read(registry)), secrets)["http"]

        assert registry.ingest_credentials.get("north") == both
        assert lines() == "north:token-new\nnorth:token-old\n"
        registry.ingest_credentials.put(both.without_previous())
        assert lines() == "north:token-new\n"

        drop_token(secrets, both)
        assert secrets.get_or_none(credential_secret_path(first)) is None
        assert secrets.get_or_none(credential_secret_path(both)) is None

    @pytest.mark.parametrize("gone", ["disabled", "deleted"])
    def test_an_org_that_is_disabled_or_gone_leaves_every_site(self, registry, secrets, gone):
        if gone == "deleted":
            registry.delete("beta")
        # west has beta alone, so it goes, then far, which forwards to west alone.
        for site in (
            _site("north", ("acme", ["dns"]), ("beta", ["dns"]), forwards=["west"]),
            _site("west", ("beta", ["dns"])),
            _site("far", forwards=["west"]),
        ):
            registry.ingest_credentials.put(site)
            store_token(secrets, site, f"token-{site.name}")
        if gone == "disabled":
            registry.update("beta", enabled=False)
        tenancy = Tenancy.read(registry)

        assert compile_ingest_bindings(tenancy) == {
            "credentials": {
                "north": {
                    "relay": {
                        "writes": [
                            {"org": "acme-prod", "sources": ["dns"]},
                            {"org": "acme-dev", "sources": ["dns"]},
                        ],
                        "forwards": [],
                    }
                }
            }
        }
        assert bearer_entries(accepted_credentials(tenancy), secrets)["http"] == (
            "north:token-north\n"
        )

    @pytest.mark.parametrize("left_out", ["owner disabled", "org unreadable", "target gone"])
    def test_a_site_left_out_of_the_bindings_loses_its_token(self, registry, secrets, left_out):
        site = _site("north", ("beta", ["dns"]), org="acme")
        if left_out == "target gone":
            site = _site("north", forwards=["gone"], org="acme")
        elif left_out == "org unreadable":
            site = _site("north", ("beta", ["dns"]), ("acme", ["dns"]), org="acme")
        registry.ingest_credentials.put(site)
        store_token(secrets, site, "token-north")
        if left_out == "owner disabled":
            registry.update("acme", enabled=False)
        elif left_out == "org unreadable":
            (registry._dir / "beta.yaml").write_text("org_ids: [", encoding="utf-8")
        tenancy = Tenancy.read(registry)

        assert compile_ingest_bindings(tenancy) == {"credentials": {}}
        assert bearer_entries(accepted_credentials(tenancy), secrets)["http"] == "\n"

    @pytest.mark.parametrize(
        ("relay", "told"),
        [("read", 0), ("unmounted", 0), ("missing", 1), ("broken", 1)],
    )
    def test_a_receiver_that_reads_no_relay_gets_no_site_and_no_token_of_one(
        self, registry, secrets, tmp_path, monkeypatch, relay, told
    ):
        sites = [_site("north", ("beta", ["dns"])), _site("south", forwards=["north"])]
        for credential in (*sites, _credential()):
            registry.ingest_credentials.put(credential)
            store_token(secrets, credential, f"token-{credential.name}")
        mount_receiver(monkeypatch, tmp_path / "contract", relay)
        lines: list[str] = []
        sink = logger.add(lines.append, level="WARNING", format="{message} {extra}")
        try:
            tenancy = Tenancy.read(registry)
            bound = compile_ingest_bindings(tenancy)["credentials"]
            held = bearer_entries(accepted_credentials(tenancy), secrets)["http"]
        finally:
            logger.remove(sink)
            monkeypatch.undo()

        kept = ["acme-agents", *([] if told else ["north", "south"])]
        assert list(bound) == kept
        assert held == "".join(f"{name}:token-{name}\n" for name in kept)
        left_out = [line for line in lines if "relay credentials left out" in line]
        assert len(left_out) == told
        assert all("north" in line and "south" in line for line in left_out)

    def test_a_site_s_token_goes_before_the_only_org_it_writes_to(self, registry, secrets):
        site = _site("north", ("beta", ["dns"]))
        registry.ingest_credentials.put(site)
        store_token(secrets, site, "token-north")
        left: list[str] = []
        registry.on_revoke(
            lambda after: left.append(
                bearer_entries(accepted_credentials(after(Tenancy.read(registry))), secrets)["http"]
            )
        )

        registry.update("beta", enabled=False)

        assert left == ["\n"]


class TestOrgDelete:
    def test_an_org_takes_its_credentials_with_it(self, registry):
        registry.ingest_credentials.put(_credential())

        registry.delete("acme")

        assert registry.ingest_credentials.get("acme-agents") is None

    @pytest.mark.parametrize(
        ("credential", "told"),
        [
            (_credential(orgs=["acme", "beta"]), "'acme-agents' of org 'acme'"),
            (_site("north", ("acme", ["dns"]), ("beta", ["dns"])), "'north' of org 'default'"),
            (_site("south", ("beta", ["dns"]), org="beta"), None),
        ],
        ids=["bound", "written-to", "its-own-site"],
    )
    def test_an_org_another_org_s_credential_names_is_kept(self, registry, credential, told):
        registry.ingest_credentials.put(credential)

        if told is not None:
            with pytest.raises(OrgBoundError, match=told):
                registry.delete("beta")
            assert registry.get("beta") is not None
            registry.ingest_credentials.delete(credential.name)
        registry.delete("beta")

        assert registry.get("beta") is None
        assert registry.ingest_credentials.get(credential.name) is None

    def test_every_credential_the_cascade_removes_is_reported(self, registry):
        removed: list[IngestCredential] = []
        registry.on_credential_removed(removed.append)
        registry.ingest_credentials.put(_credential(token_id="t1"))
        registry.ingest_credentials.put(_credential("acme-hec"))
        registry.ingest_credentials.put(_credential("beta-hec", org="beta"))

        registry.delete("acme")

        assert [c.name for c in removed] == ["acme-agents", "acme-hec"]
        # As stored, so a listener drops the token of exactly the mint that went.
        assert removed[0].token_id == "t1"


class TestBindings:
    """The golden ``ingest_bindings`` block dfe-receiver holds each record to."""

    def test_the_golden_bindings(self, registry):
        registry.ingest_credentials.put(
            _credential(orgs=["acme", "beta"], default_org="beta", listeners=["http", "otlp"])
        )
        registry.ingest_credentials.put(_credential("beta-hec", org="beta"))

        assert compile_ingest_bindings(Tenancy.read(registry)) == {
            "credentials": {
                "acme-agents": {
                    "orgs": ["acme-prod", "acme-dev", "beta"],
                    "default_org": "beta",
                },
                "beta-hec": {"orgs": ["beta"], "default_org": "beta"},
            }
        }

    def test_the_default_is_the_default_org_s_first_tenant_id(self, registry):
        registry.ingest_credentials.put(_credential())

        bound = compile_ingest_bindings(Tenancy.read(registry))["credentials"]["acme-agents"]

        assert bound == {"orgs": ["acme-prod", "acme-dev"], "default_org": "acme-prod"}

    def test_an_org_listed_twice_lists_its_tenant_ids_once(self, registry):
        registry.ingest_credentials.put(_credential(orgs=["acme", "beta", "acme"]))

        bound = compile_ingest_bindings(Tenancy.read(registry))["credentials"]["acme-agents"]

        assert bound["orgs"] == ["acme-prod", "acme-dev", "beta"]

    def test_an_org_s_new_tenant_id_reaches_the_binding(self, registry):
        registry.ingest_credentials.put(_credential())
        registry.update("acme", org_ids=["acme-eu"])

        bound = compile_ingest_bindings(Tenancy.read(registry))["credentials"]["acme-agents"]

        assert bound == {"orgs": ["acme-eu"], "default_org": "acme-eu"}

    def test_a_credential_naming_an_unregistered_org_is_left_unbound(self, registry):
        # Unbound, its records land in the default org alone.
        tenancy = Tenancy(orgs=tuple(registry.list()), credentials=(_credential(org="gone"),))

        assert compile_ingest_bindings(tenancy) == {"credentials": {}}

    def test_a_disabled_org_leaves_every_binding_that_names_it(self, registry):
        registry.ingest_credentials.put(_credential(orgs=["acme", "beta"]))
        registry.ingest_credentials.put(_credential("beta-hec", org="beta"))
        registry.update("beta", enabled=False)

        assert compile_ingest_bindings(Tenancy.read(registry)) == {
            "credentials": {
                "acme-agents": {"orgs": ["acme-prod", "acme-dev"], "default_org": "acme-prod"}
            }
        }

    def test_a_disabled_default_falls_to_the_owning_org(self, registry):
        # The receiver clamps a record to default_org, which has to be one of orgs.
        registry.ingest_credentials.put(_credential(orgs=["acme", "beta"], default_org="beta"))
        registry.update("beta", enabled=False)

        bound = compile_ingest_bindings(Tenancy.read(registry))["credentials"]["acme-agents"]

        assert bound == {"orgs": ["acme-prod", "acme-dev"], "default_org": "acme-prod"}

    def test_a_re_enabled_org_is_bound_again(self, registry):
        registry.ingest_credentials.put(_credential(orgs=["acme", "beta"], default_org="beta"))
        registry.update("beta", enabled=False)
        registry.update("beta", enabled=True)

        bound = compile_ingest_bindings(Tenancy.read(registry))["credentials"]["acme-agents"]

        assert bound == {"orgs": ["acme-prod", "acme-dev", "beta"], "default_org": "beta"}

    def test_every_binding_is_one_the_receiver_s_schema_takes(self, registry):
        import json
        from pathlib import Path

        from dfe_engine.appmgmt import contract
        from dfe_engine.services.registry import judge_config

        registry.ingest_credentials.put(_credential(orgs=["acme", "beta"], default_org="beta"))
        compiled = compile_ingest_bindings(Tenancy.read(registry))

        emitted = Path(__file__).parents[2] / "fixtures" / "contract" / "dfe-receiver"
        receiver = contract.AppContract(
            service="dfe-receiver",
            available=True,
            source=contract.ContractSource.MOUNT,
            schema=json.loads((emitted / contract.SCHEMA_FILE).read_text()),
        )
        result = judge_config(receiver, {"ingest_bindings": compiled})
        assert (result.errors, result.warnings) == ([], [])


class TestTokens:
    def test_a_minted_token_holds_neither_of_the_receiver_s_separators(self):
        tokens = {mint_token() for _ in range(50)}

        assert len(tokens) == 50
        assert not any(":" in token or "\n" in token for token in tokens)
        assert min(len(token) for token in tokens) >= 43

    def test_each_listener_gets_a_line_per_credential_it_accepts(self, registry, secrets):
        both = _credential(listeners=["http", "otlp"])
        hec = _credential("beta-hec", org="beta", listeners=["splunk_hec"])
        store_token(secrets, both, "token-a")
        store_token(secrets, hec, "token-b")

        entries = bearer_entries([hec, both], secrets)

        assert entries["http"] == "acme-agents:token-a\n"
        assert entries["otlp"] == "acme-agents:token-a\n"
        assert entries["splunk_hec"] == "beta-hec:token-b\n"
        assert set(entries) == set(BEARER_LISTENERS)

    @pytest.mark.parametrize(
        ("backend", "source"),
        [
            (
                SecretsSettings(provider="aws", region="ap-southeast-2", name_prefix="dfe-a"),
                "aws:dfe-a/ingest/bearer-tokens/http",
            ),
            (
                SecretsSettings(provider="openbao", mount="kv-dfe"),
                "vault:kv-dfe/ingest/bearer-tokens/http:value",
            ),
            (
                SecretsSettings(provider="vault", mount="kv-dfe"),
                "vault:kv-dfe/ingest/bearer-tokens/http:value",
            ),
            (
                # The engine's own volume is mounted into the receiver, not shared by path.
                SecretsSettings(provider="file", path="/app/config/.secrets"),
                "file:/var/run/secrets/dfe/ingest-bearer-tokens/http",
            ),
        ],
        ids=["aws", "openbao", "vault", "file"],
    )
    def test_the_receiver_reads_the_secret_where_the_backend_holds_it(self, backend, source):
        assert bearer_secret_source("http", backend) == source

    def test_a_listener_no_credential_names_holds_no_token(self, secrets):
        # Never empty, so a backend that refuses an empty value still takes it.
        assert bearer_entries([], secrets) == dict.fromkeys(BEARER_LISTENERS, "\n")

    def test_a_credential_with_no_stored_token_is_left_out(self, secrets):
        assert bearer_entries([_credential()], secrets)["http"] == "\n"

    def test_a_sync_rewrites_only_what_changed(self, registry, secrets):
        credential = _credential()
        registry.ingest_credentials.put(credential)
        store_token(secrets, credential, "token-a")

        first = sync_bearer_tokens(registry, secrets)
        second = sync_bearer_tokens(registry, secrets)

        assert first == list(BEARER_LISTENERS)
        assert second == []
        assert secrets.get(bearer_secret_path("http")) == "acme-agents:token-a\n"

    def test_a_deleted_credential_s_token_leaves_every_listener(self, registry, secrets):
        credential = _credential(listeners=list(BEARER_LISTENERS))
        registry.ingest_credentials.put(credential)
        store_token(secrets, credential, "token-a")
        sync_bearer_tokens(registry, secrets)

        registry.ingest_credentials.delete(credential.name)
        drop_token(secrets, credential)
        sync_bearer_tokens(registry, secrets)

        assert secrets.get_or_none(credential_secret_path(credential)) is None
        for listener in BEARER_LISTENERS:
            assert "token-a" not in secrets.get(bearer_secret_path(listener))

    def test_each_mint_stores_its_token_apart(self, secrets):
        first = _credential(token_id="aa")
        second = first.model_copy(update={"token_id": "bb"})
        store_token(secrets, first, "token-a")
        store_token(secrets, second, "token-b")

        drop_token(secrets, first)

        assert secrets.get_or_none(credential_secret_path(first)) is None
        assert secrets.get_or_none(credential_secret_path(second)) == "token-b"

    def test_a_new_token_id_is_new_every_time(self):
        assert len({new_token_id() for _ in range(50)}) == 50

    def test_no_token_id_is_part_of_the_etag_content(self):
        plain = _credential(token_id="aa").content()

        assert _credential(token_id="bb").content() == plain
        assert _credential(token_id="aa", previous_token_id="bb").content() == plain
        assert "previous_token_id" not in plain

    def test_a_disabled_org_s_credential_is_not_accepted(self, registry, secrets):
        registry.ingest_credentials.put(_credential())
        registry.ingest_credentials.put(_credential("beta-hec", org="beta"))
        registry.update("acme", enabled=False)

        assert [c.name for c in accepted_credentials(Tenancy.read(registry))] == ["beta-hec"]
