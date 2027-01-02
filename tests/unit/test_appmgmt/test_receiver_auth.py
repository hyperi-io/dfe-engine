#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_receiver_auth.py
#  Purpose:      A receiver listener authenticates while an ingest credential it accepts lists it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each bearer listener's receiver auth, compiled from the credentials and the secrets backend.

A listener runs ``mode: none`` until a credential lists it, then reads its tokens from the
secret the engine writes for it until an operator opens it. The blocks are asserted as exact dicts per
backend, because a wrong one either leaves the listener open or refuses every sender.
"""

import errno
import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from scalo.secrets import SecretsError

from dfe_engine.appmgmt import appconfig, catalogue, instances, routing
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.orgs.ingest_credentials import (
    SYNTHETIC_DATA_CREDENTIAL,
    CredentialChangedError,
    IngestCredential,
)
from dfe_engine.orgs.ingest_tokens import store_token, sync_bearer_tokens
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.orgs.token_listeners import (
    PLAIN_FILE,
    ListNotReadError,
    TokenListenerStore,
    UnreadableListenersError,
)
from dfe_engine.secrets import build_secrets
from dfe_engine.services.registry import default_configs
from dfe_engine.settings import DFESettings, SecretsSettings
from dfe_engine.source.models import Source
from dfe_engine.yaml_utils import yaml_dump, yaml_dump_string, yaml_load, yaml_load_string
from tests.support.config_schema import definitions, type_mismatches, unread_keys
from tests.support.present import present
from tests.support.producer_contract import DFE_RECEIVER, producer_file

from .conftest import FakeRegistry

RECEIVER = "dfe-receiver"

# Where the deployment mounts the file backend's ingest/bearer-tokens directory in the receiver.
FILE_MOUNT = "/var/run/secrets/dfe/ingest-bearer-tokens"

NONE = {"mode": "none"}

# A revoked credential's token stops within this plus the kubelet sync of a mounted Secret.
REFRESH = 60

# The receiver config section of each bearer listener, by the block the compile emits for it.
BLOCKS = {
    "server_auth": "server",
    "grpc_auth": "grpc",
    "otlp_auth": "otlp",
    "splunk_hec_auth": "splunk_hec",
    "prometheus_rw_auth": "prometheus_rw",
}

ORGS = (
    Org(name="default", org_ids=["default"]),
    Org(name="acme", org_ids=["acme-prod"]),
    Org(name="beta"),
)
AGENTS = IngestCredential(
    name="acme-agents", org="acme", orgs=["acme"], default_org="acme", listeners=["http", "otlp"]
)
HEC = IngestCredential(
    name="beta-hec", org="beta", orgs=["beta"], default_org="beta", listeners=["splunk_hec"]
)
SYNTHETIC = IngestCredential(
    name=SYNTHETIC_DATA_CREDENTIAL,
    org="acme",
    orgs=["acme"],
    default_org="acme",
    listeners=["http"],
)
TENANCY = Tenancy(orgs=ORGS, credentials=(AGENTS, HEC))
NO_CREDENTIAL = Tenancy(orgs=ORGS)

BACKENDS = {
    "aws": SecretsSettings(provider="aws", region="ap-southeast-2", name_prefix="dfe/dev/engine"),
    "openbao": SecretsSettings(provider="openbao", addr="https://bao:8200", mount="kv-dfe"),
    "vault": SecretsSettings(provider="vault", addr="https://vault:8200", mount="kv-dfe"),
    "file": SecretsSettings(provider="file", path="/app/config/.secrets"),
}

# Each listener's secret_source on each backend, with {listener} its transport label.
SOURCES = {
    "aws": "aws:dfe/dev/engine/ingest/bearer-tokens/{listener}",
    "openbao": "vault:kv-dfe/ingest/bearer-tokens/{listener}:value",
    "vault": "vault:kv-dfe/ingest/bearer-tokens/{listener}:value",
    "file": "file:/var/run/secrets/dfe/ingest-bearer-tokens/{listener}",
}


def _on(settings, backend: SecretsSettings):
    return settings.model_copy(update={"secrets": backend})


def _sources() -> FakeRegistry:
    doc = {
        "source": "filebeat",
        "state": "active",
        "match": {"field": "_json.app", "operator": "equals", "value": "filebeat"},
    }
    return FakeRegistry([Source.model_validate(doc)])


def _auth(settings, tenancy: Tenancy) -> dict:
    """The auth blocks of the receiver compile, by block name."""
    app = catalogue.descriptor(RECEIVER)
    compiled = routing.compile_for(app, _sources(), settings, tenancy=tenancy)
    return {name: block for name, block in compiled.items() if name in BLOCKS}


def _bearer(backend: str, listener: str) -> dict:
    source = SOURCES[backend].format(listener=listener)
    return {"mode": "bearer", "bearer": {"secret_source": source, "refresh_interval_secs": REFRESH}}


def _overlay() -> dict:
    return instances.initial_overlay(instances.instance_of(RECEIVER, "default"))


class TestManifest:
    def test_the_receiver_owns_each_bearer_listener_s_auth(self):
        paths = catalogue.descriptor(RECEIVER).routing_paths
        assert {name: paths.get(name) for name in BLOCKS} == {
            name: f"config.{section}.auth" for name, section in BLOCKS.items()
        }


class TestGolden:
    @pytest.mark.parametrize("backend", sorted(BACKENDS))
    def test_a_listener_a_credential_lists_reads_the_engine_s_secret(self, settings, backend):
        assert _auth(_on(settings, BACKENDS[backend]), TENANCY) == {
            "server_auth": _bearer(backend, "http"),
            "grpc_auth": NONE,
            "otlp_auth": _bearer(backend, "otlp"),
            "splunk_hec_auth": _bearer(backend, "splunk_hec"),
            "prometheus_rw_auth": NONE,
        }

    def test_the_aws_source_names_the_secret_whole(self, settings):
        auth = _auth(_on(settings, BACKENDS["aws"]), TENANCY)
        assert auth["server_auth"] == {
            "mode": "bearer",
            "bearer": {
                "secret_source": "aws:dfe/dev/engine/ingest/bearer-tokens/http",
                "refresh_interval_secs": REFRESH,
            },
        }

    @pytest.mark.parametrize("backend", sorted(BACKENDS))
    def test_with_no_credential_every_listener_runs_none(self, settings, backend):
        assert _auth(_on(settings, BACKENDS[backend]), NO_CREDENTIAL) == dict.fromkeys(BLOCKS, NONE)

    def test_an_openbao_mount_left_empty_names_the_path_as_the_engine_writes_it(self, settings):
        backend = SecretsSettings(provider="openbao", addr="https://bao:8200", mount="")
        auth = _auth(_on(settings, backend), TENANCY)
        assert auth["server_auth"]["bearer"] == {
            "secret_source": "vault:ingest/bearer-tokens/http:value",
            "refresh_interval_secs": REFRESH,
        }


class TestLiveCredentials:
    def test_a_disabled_org_s_credential_closes_no_listener_by_itself(self, settings):
        acme_off = ORGS[1].model_copy(update={"enabled": False})
        disabled = Tenancy(orgs=(ORGS[0], acme_off, ORGS[2]), credentials=TENANCY.credentials)

        assert _auth(settings, disabled) == {
            "server_auth": NONE,
            "grpc_auth": NONE,
            "otlp_auth": NONE,
            "splunk_hec_auth": _bearer("file", "splunk_hec"),
            "prometheus_rw_auth": NONE,
        }

    def test_a_credential_whose_org_is_gone_authenticates_nothing(self, settings):
        orphaned = Tenancy(orgs=ORGS[:2], credentials=(HEC,))
        assert _auth(settings, orphaned) == dict.fromkeys(BLOCKS, NONE)

    def test_the_engine_s_synthetic_data_credential_turns_no_listener_on(self, settings):
        synthetic = Tenancy(orgs=ORGS, credentials=(SYNTHETIC,))
        assert _auth(settings, synthetic) == dict.fromkeys(BLOCKS, NONE)

    def test_a_synced_overlay_follows_the_org_switch(self, tmp_path, settings):
        registry = OrgRegistry(tmp_path / "orgs")
        registry.create("default", display_name="Default", org_ids=["default"])
        registry.create("acme")
        registry.ingest_credentials.put(AGENTS)
        app = catalogue.descriptor(RECEIVER)
        doc = _overlay()

        routing.sync(app, doc, _sources(), settings, tenancy=Tenancy.read(registry))
        assert doc["config"]["server"]["auth"] == _bearer("file", "http")

        registry.update("acme", enabled=False)
        routing.sync(app, doc, _sources(), settings, tenancy=Tenancy.read(registry))
        assert doc["config"]["server"]["auth"] == _bearer("file", "http")
        assert doc["config"]["otlp"]["auth"] == _bearer("file", "otlp")

    def test_a_listener_opened_by_hand_is_drift_and_is_shut_again(self, settings):
        app = catalogue.descriptor(RECEIVER)
        doc = _overlay()
        routing.sync(app, doc, _sources(), settings, tenancy=TENANCY)
        doc["config"]["server"]["auth"] = NONE

        assert routing.status(app, doc, _sources(), settings, tenancy=TENANCY).drift is True
        assert routing.sync(app, doc, _sources(), settings, tenancy=TENANCY) is True
        assert doc["config"]["server"]["auth"] == _bearer("file", "http")


def _stored_orgs(tmp_path) -> OrgRegistry:
    """A registry holding the three orgs and no credential."""
    registry = OrgRegistry(tmp_path / "orgs")
    registry.create("default", display_name="Default", org_ids=["default"])
    registry.create("acme")
    registry.create("beta")
    return registry


def _modes(settings, registry: OrgRegistry) -> dict[str, str]:
    """Each bearer listener's compiled mode, by config section."""
    auth = _auth(settings, Tenancy.read(registry))
    return {BLOCKS[name]: block["mode"] for name, block in auth.items()}


# server and otlp are what AGENTS lists.
CLOSED = {
    "server": "bearer",
    "grpc": "none",
    "otlp": "bearer",
    "splunk_hec": "none",
    "prometheus_rw": "none",
}
OPEN = dict.fromkeys(CLOSED, "none")


def _delete_it(registry: OrgRegistry) -> None:
    registry.ingest_credentials.delete(AGENTS.name)


def _disable_its_org(registry: OrgRegistry) -> None:
    registry.update("acme", enabled=False)


def _delete_its_org(registry: OrgRegistry) -> None:
    registry.delete("acme")


def _move_it_to_grpc(registry: OrgRegistry) -> None:
    moved = AGENTS.model_copy(update={"listeners": ["grpc"]})
    registry.ingest_credentials.put(moved, current=AGENTS)


class TestAClosedListener:
    """A listener a credential listed needs a token until an operator opens it."""

    @pytest.mark.parametrize(
        ("last_goes", "modes"),
        [
            (_delete_it, CLOSED),
            (_disable_its_org, CLOSED),
            (_delete_its_org, CLOSED),
            (_move_it_to_grpc, {**CLOSED, "grpc": "bearer"}),
        ],
        ids=["deleted", "org-disabled", "org-deleted", "edited-off"],
    )
    def test_it_stays_closed_after_its_last_credential_goes(
        self, tmp_path, settings, last_goes, modes
    ):
        registry = _stored_orgs(tmp_path)
        registry.ingest_credentials.put(AGENTS)

        last_goes(registry)

        assert _modes(settings, registry) == modes

    def test_a_recreated_credential_leaves_it_closed_when_it_goes_again(self, tmp_path, settings):
        registry = _stored_orgs(tmp_path)
        for _ in range(2):
            registry.ingest_credentials.put(AGENTS)
            registry.ingest_credentials.delete(AGENTS.name)

        assert _modes(settings, registry) == CLOSED

    def test_one_never_listed_or_listed_by_the_engine_s_credential_alone_stays_open(
        self, tmp_path, settings
    ):
        registry = _stored_orgs(tmp_path)
        assert _modes(settings, registry) == OPEN

        registry.ingest_credentials.put(SYNTHETIC)
        registry.ingest_credentials.delete(SYNTHETIC.name)

        assert _modes(settings, registry) == OPEN
        assert registry.token_listeners.get() == frozenset()

    def test_opening_it_reopens_it(self, tmp_path, settings):
        registry = _stored_orgs(tmp_path)
        registry.ingest_credentials.put(AGENTS)
        registry.ingest_credentials.delete(AGENTS.name)

        opened = registry.token_listeners.release(["http", "grpc"], actor="op")

        assert opened == {"http"}
        assert _modes(settings, registry) == {**CLOSED, "server": "none"}

    def test_a_disable_keeps_an_edit_made_while_it_waits(self, tmp_path, monkeypatch):
        registry = _stored_orgs(tmp_path)
        registry.ingest_credentials.put(AGENTS)
        peer = OrgRegistry(tmp_path / "orgs")
        real = registry.token_listeners.require

        def waiting(*args, **kwargs):
            done = real(*args, **kwargs)
            peer.update("acme", org_ids=["acme-new"])
            return done

        monkeypatch.setattr(registry.token_listeners, "require", waiting)

        with pytest.raises(ValueError, match="changed"):
            registry.update("acme", enabled=False)

        org = present(peer.get("acme"))
        assert (org.enabled, org.org_ids) == (True, ["acme-new"])

    def test_it_is_stored_before_the_credential_is(self, tmp_path, settings, monkeypatch):
        registry = _stored_orgs(tmp_path)

        def died():
            raise SystemExit("the replica died mid-write")

        @contextmanager
        def dies_placing_it(*_args, **_kwargs):
            yield died

        monkeypatch.setattr("dfe_engine.orgs.ingest_credentials.yaml_staged", dies_placing_it)
        with pytest.raises(SystemExit):
            registry.ingest_credentials.put(AGENTS)

        assert registry.ingest_credentials.get(AGENTS.name) is None
        assert _modes(settings, registry) == CLOSED

    @pytest.mark.parametrize("fault", ["moved", "revoke", "disk"])
    def test_a_refused_write_leaves_each_listener_as_it_was(
        self, tmp_path, settings, monkeypatch, fault
    ):
        registry = _stored_orgs(tmp_path)
        registry.token_listeners.require(["otlp"])
        before = _modes(settings, registry)
        real = registry.token_listeners.require

        def refuse() -> None:
            raise SecretsError("refused")

        def require(listeners):
            done = real(listeners)
            if fault == "moved":  # by an editor, which takes no lock
                path = tmp_path / "orgs" / "ingest-credentials" / f"{AGENTS.name}.yaml"
                yaml_dump(AGENTS.model_dump(mode="json", exclude={"name"}), path)
            return done

        @contextmanager
        def full(*_args, **_kwargs):
            def place():
                raise OSError(errno.ENOSPC, "full")

            yield place

        monkeypatch.setattr(registry.token_listeners, "require", require)
        if fault == "disk":
            monkeypatch.setattr("dfe_engine.orgs.ingest_credentials.yaml_staged", full)
        raised = {"moved": CredentialChangedError, "revoke": SecretsError, "disk": OSError}

        with pytest.raises(raised[fault]):
            registry.ingest_credentials.put(AGENTS, revoke=refuse if fault == "revoke" else None)

        assert registry.token_listeners.get() == {"otlp"}
        if fault != "moved":
            assert _modes(settings, registry) == before

    def test_an_org_enabled_again_closes_what_was_opened_while_it_was_off(self, tmp_path, settings):
        registry = _stored_orgs(tmp_path)
        registry.ingest_credentials.put(AGENTS)
        registry.update("acme", enabled=False)
        registry.token_listeners.release(["http", "otlp"], actor="op")
        assert _modes(settings, registry) == OPEN

        registry.update("acme", enabled=True)
        sync_bearer_tokens(registry, build_secrets(SecretsSettings(path=str(tmp_path / "s"))))
        registry.update("acme", enabled=False)

        assert _modes(settings, registry) == CLOSED

    @pytest.mark.parametrize(
        "content",
        [
            "token_required: [http",
            "token_required: http\n",
            "token_required: [htp]\n",
            "- http\n",
            "",
            "{}\n",
            "token_requird: [http]\n",
        ],
        ids=[
            "not-yaml",
            "not-a-list",
            "unknown-listener",
            "not-a-mapping",
            "empty-file",
            "no-key",
            "misspelt-key",
        ],
    )
    def test_a_doc_that_cannot_be_read_closes_every_listener(self, tmp_path, settings, content):
        registry = _stored_orgs(tmp_path)
        doc = tmp_path / PLAIN_FILE
        doc.parent.mkdir(parents=True)
        doc.write_text(content, encoding="utf-8")

        assert _modes(settings, registry) == dict.fromkeys(CLOSED, "bearer")
        with pytest.raises(UnreadableListenersError, match="ingest-listeners doc") as refused:
            registry.token_listeners.release(["http"], actor="op")
        assert not [line for line in content.splitlines() if line in str(refused.value)]
        assert doc.read_text(encoding="utf-8") == content

    def test_a_disk_error_under_the_deploy_repo_is_one_to_send_again(self, tmp_path, monkeypatch):
        crud = GitCrud(
            GitopsRepo(local_path=str(tmp_path / "deploy"), push=False), default_registry()
        )
        store = TokenListenerStore(config_dir=tmp_path, crud=crud)
        store.require(["http"])

        def failing(_path):
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr("dfe_engine.gitcrud.engine.yaml_load_scoped", failing)

        with pytest.raises(ListNotReadError, match="Input/output error"):
            store.get()

    @pytest.mark.parametrize("gitops", [False, True], ids=["config-dir", "deploy-repo"])
    @pytest.mark.parametrize("broken", ["link-loop", "file-for-a-directory"])
    def test_a_path_that_never_opens_is_unreadable(self, tmp_path, broken, gitops):
        root = tmp_path / "deploy" if gitops else tmp_path
        crud = (
            GitCrud(GitopsRepo(local_path=str(root), push=False), default_registry())
            if gitops
            else None
        )
        listeners = TokenListenerStore(config_dir=tmp_path, crud=crud)
        assert listeners.get() == set()
        doc = root / PLAIN_FILE
        if broken == "link-loop":
            doc.parent.mkdir(parents=True)
            doc.symlink_to(doc.name)
        else:
            (root / "governance").write_text("", encoding="utf-8")

        with pytest.raises(UnreadableListenersError, match="ingest-listeners doc"):
            listeners.get()

    def test_a_write_another_commit_beats_is_read_again(self, tmp_path, monkeypatch):
        crud = GitCrud(
            GitopsRepo(local_path=str(tmp_path / "deploy"), push=False), default_registry()
        )
        store = TokenListenerStore(config_dir=tmp_path, crud=crud)
        store.require(["grpc"])
        real = crud.put

        def beaten_once(*args, **kwargs):
            monkeypatch.setattr(crud, "put", real)
            TokenListenerStore(config_dir=tmp_path, crud=crud).require(["otlp"])
            return real(*args, **kwargs)

        monkeypatch.setattr(crud, "put", beaten_once)

        assert store.require(["http"]) == {"http"}
        assert store.get() == {"http", "grpc", "otlp"}
        assert crud.get("gov_settings", "ingest_listeners") == {
            "token_required": ["grpc", "http", "otlp"]
        }


class TestFileMount:
    def test_the_file_source_is_the_engine_s_file_under_the_receiver_s_mount(
        self, tmp_path, settings
    ):
        # The deployment mounts <root>/ingest/bearer-tokens at FILE_MOUNT in the receiver.
        root = tmp_path / "secrets"
        backend = SecretsSettings(provider="file", path=str(root))
        registry = OrgRegistry(tmp_path / "orgs")
        registry.create("default", display_name="Default", org_ids=["default"])
        registry.create("acme")
        registry.ingest_credentials.put(AGENTS)
        secrets = build_secrets(backend)
        store_token(secrets, AGENTS, "token-a")
        sync_bearer_tokens(registry, secrets)

        auth = _auth(_on(settings, backend), Tenancy.read(registry))

        for block, listener in (("server_auth", "http"), ("otlp_auth", "otlp")):
            source = auth[block]["bearer"]["secret_source"]
            assert source == f"file:{FILE_MOUNT}/{listener}"
            written = root / "ingest" / "bearer-tokens" / listener
            assert written.read_text(encoding="utf-8") == "acme-agents:token-a\n"


@pytest.fixture(scope="module")
def receiver_schema() -> dict:
    """dfe-receiver's config schema at its pinned release, or the checkout named for it."""
    source = producer_file(DFE_RECEIVER, "docs/config-schema.json")
    schema = json.loads(source.text)
    # A reshaped schema must fail here, not pass every walk against nothing.
    assert schema.get("properties"), f"no top-level fields in {source.origin}"
    return schema


class TestProducerContract:
    @pytest.mark.parametrize("tenancy", [TENANCY, NO_CREDENTIAL], ids=["credentials", "none"])
    @pytest.mark.parametrize("backend", sorted(BACKENDS))
    def test_the_rendered_receiver_config_is_one_the_receiver_reads(
        self, receiver_schema, settings, backend, tenancy
    ):
        app = catalogue.descriptor(RECEIVER)
        doc = _overlay()
        routing.sync(app, doc, _sources(), _on(settings, BACKENDS[backend]), tenancy=tenancy)
        config = doc["config"]
        defs = definitions(receiver_schema)

        assert {config[section]["auth"]["mode"] for section in BLOCKS.values()} <= {
            "none",
            "bearer",
        }
        assert unread_keys(config, receiver_schema, defs) == []
        assert type_mismatches(config, receiver_schema, defs) == []


EVERY_LISTENER = IngestCredential(
    name="acme-all",
    org="acme",
    orgs=["acme"],
    default_org="acme",
    listeners=["http", "grpc", "otlp", "splunk_hec", "prometheus_rw"],
)
TENANCIES = {
    "some": TENANCY,
    "every": Tenancy(orgs=ORGS, credentials=(EVERY_LISTENER,)),
    "none": NO_CREDENTIAL,
}


class TestCompiledAuthOverTheTemplate:
    """A deployment that takes the seeded production config as its receiver base runs the compiled auth.

    The seed is written on one backend and the engine compiles on another, so a
    listener reading the compiled secret could not have got it from the seed.
    """

    @pytest.mark.parametrize("tenancy", sorted(TENANCIES))
    @pytest.mark.parametrize("template_backend", ["aws", "openbao"])
    @pytest.mark.parametrize("engine_backend", ["aws", "openbao"])
    def test_every_listener_runs_the_compiled_block(
        self, crud, tmp_path, engine_backend, template_backend, tenancy
    ):
        seed_settings = DFESettings(env="dev", secrets=BACKENDS[template_backend])
        template = yaml_load_string(default_configs(seed_settings)["receiver-production.yaml"])
        settings = DFESettings(
            env="dev",
            transport={"default": "bus"},
            secrets=BACKENDS[engine_backend],
            deployment={
                "profile": "docker-single",
                "target": "docker",
                "app_config_dir": str(tmp_path / "app-config"),
                "app_config_base_dir": str(tmp_path / "base"),
                "app_config_mount": "/etc/dfe/apps",
                "app_env_dir": str(tmp_path / "app-env"),
            },
        )
        base = Path(settings.deployment.app_config_base_dir)
        base.mkdir()
        (base / f"{RECEIVER}.yaml").write_text(yaml_dump_string(template), encoding="utf-8")
        app = catalogue.descriptor(RECEIVER)
        instance = instances.instance_of(RECEIVER, "default")
        doc = instances.initial_overlay(instance)
        routing.sync(app, doc, _sources(), settings, tenancy=TENANCIES[tenancy])
        crud.put(instances.HELMVARS_CLASS, instance.overlay_name, doc, "test", message="test")

        appconfig.render(crud, settings)

        rendered = yaml_load(Path(settings.deployment.app_config_dir) / RECEIVER / app.config_file)
        compiled = _auth(settings, TENANCIES[tenancy])
        for block, section in BLOCKS.items():
            runs = rendered[section]["auth"]
            assert runs["mode"] == compiled[block]["mode"], (section, runs)
            if compiled[block]["mode"] == "bearer":
                assert runs["bearer"]["secret_source"] == compiled[block]["bearer"]["secret_source"]
                assert runs["bearer"]["refresh_interval_secs"] == REFRESH


class TestSeededProductionConfig:
    @pytest.mark.parametrize("backend", ["aws", "openbao"])
    def test_the_seeded_production_config_holds_no_value_the_receiver_refuses(
        self, receiver_schema, backend
    ):
        engine = DFESettings(env="dev", secrets=BACKENDS[backend])
        seeded = yaml_load_string(default_configs(engine)["receiver-production.yaml"])

        assert type_mismatches(seeded, receiver_schema, definitions(receiver_schema)) == []
