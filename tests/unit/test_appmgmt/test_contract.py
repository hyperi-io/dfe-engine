#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_contract.py
#  Purpose:      Tests for the container-contract reader and its config resolver
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The reader and resolver, against the contracts the six pinned images emitted.

The fixtures are the real files, byte for byte, so a flattener that stops
descending or starts double counting shows up as a changed leaf total rather than
as a plausible-looking list nobody checks.
"""

import copy
import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest
from common.contract_mount import widget_field, write_mount

from dfe_engine.appmgmt import catalogue, contract
from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.engine import get_path, set_path
from dfe_engine.gitops.repo import GitopsRepo

FIXTURES = Path(__file__).parents[2] / "fixtures" / "contract"


def _env(service: str, name: str) -> str:
    """The env name ``service`` reads for ``name``, under the app's own prefix."""
    return f"{service.upper().replace('-', '_')}_{name}"


# Schemas from the builds that hold each source acknowledgement until delivery,
# copied byte for byte from each app's docs/config-schema.json: dfe-receiver
# f61c903, dfe-loader 412f65d82d393b0fde0e0c92deca90d7ce3ff818, dfe-transform-vrl 7d69340, dfe-archiver 29f201a,
# dfe-transform-vector 36dbfa6, dfe-fetcher 0ab0317.
HELD = Path(__file__).parents[2] / "fixtures" / "contract-acknowledgements"

# Every block of each app that holds its acknowledgement, as its schema declares it.
HOLDING_BLOCKS = [
    ("dfe-receiver", "server"),
    ("dfe-receiver", "grpc"),
    ("dfe-receiver", "otlp"),
    ("dfe-receiver", "splunk_hec"),
    ("dfe-receiver", "lumberjack"),
    ("dfe-receiver", "fluent"),
    ("dfe-receiver", "webhook"),
    ("dfe-receiver", "prometheus_rw"),
    ("dfe-loader", "kafka"),
    ("dfe-loader", "grpc"),
    ("dfe-transform-vrl", "source"),
    ("dfe-archiver", "kafka"),
    ("dfe-archiver", "grpc"),
    ("dfe-transform-vector", "source"),
    ("dfe-fetcher", "extractors.vector"),
]

# What each app's contract flattens to. Asserted exactly: these move only when an
# app changes its own config or the flattener changes what it counts as an option.
LEAF_COUNTS = {
    "dfe-receiver": 569,
    "dfe-loader": 210,
    "dfe-archiver": 123,
    "dfe-fetcher": 412,
    "dfe-transform-vrl": 101,
    "dfe-transform-vector": 122,
}

APPS = sorted(LEAF_COUNTS)

# The receiver's listener addresses, each bound to a port its contract opens.
RECEIVER_LISTENERS = (
    "config.server.bind_address",
    "config.otlp.grpc_bind_address",
    "config.otlp.http_bind_address",
    "config.lumberjack.bind_address",
    "config.splunk_hec.bind_address",
    "config.prometheus_rw.bind_address",
    "config.webhook.bind_address",
    "config.syslog.tcp_bind_address",
    "config.syslog.udp_bind_address",
    "config.syslog.tls_bind_address",
    "config.fluent.bind_address",
    "config.gelf.bind_address",
    "config.flow.bind_address",
    "config.one_way_udp.listen.address",
)

# The placeholder dfe-loader's schema carries as the default of every marked
# secret. An operator shown this in a box types around it.
REDACTED = "***REDACTED***"


def _contract(service: str) -> contract.AppContract:
    return contract.load_contract(service, FIXTURES)


def _marked_root(root: Path, marker: str = contract.SECRET_MARKERS[0]) -> Path:
    """A mounted dfe-receiver contract whose one marked field has a name that says nothing."""
    schema = {
        "type": "object",
        "properties": {
            "server": {
                "type": "object",
                "properties": {"banner": {"type": "string", marker: True}},
            }
        },
    }
    (root / "dfe-receiver").mkdir()
    (root / "dfe-receiver" / contract.SCHEMA_FILE).write_text(json.dumps(schema))
    return root


class TestReadingTheMount:
    def test_a_deployment_that_mounts_nothing_says_so(self, tmp_path):
        found = contract.load_contract("dfe-loader", tmp_path)
        assert found.available is False
        assert found.source == contract.ContractSource.ABSENT
        assert found.schema == {}
        assert found.pinned_ref is None

    def test_an_app_with_no_directory_says_so(self):
        found = contract.load_contract("dfe-nonesuch", FIXTURES)
        assert found.available is False
        assert found.source == contract.ContractSource.ABSENT

    def test_a_directory_with_no_schema_says_so(self, tmp_path):
        (tmp_path / "dfe-loader").mkdir()
        found = contract.load_contract("dfe-loader", tmp_path)
        assert found.available is False

    @pytest.mark.parametrize("service", APPS)
    def test_every_emitted_contract_loads(self, service):
        found = _contract(service)
        assert found.available is True
        assert found.source == contract.ContractSource.MOUNT
        assert found.schema_version == "https://json-schema.org/draft/2020-12/schema"
        assert found.schema["title"] == "Config"

    def test_the_emit_step_reports_which_image_wrote_it(self, tmp_path):
        app = tmp_path / "dfe-loader"
        app.mkdir()
        (app / contract.SCHEMA_FILE).write_text(json.dumps({"type": "object"}))
        (app / contract.SOURCE_FILE).write_text(
            json.dumps({"ref": "ghcr.io/x/dfe-loader@sha256:a"})
        )
        assert contract.load_contract("dfe-loader", tmp_path).pinned_ref == (
            "ghcr.io/x/dfe-loader@sha256:a"
        )

    def test_no_source_file_is_not_a_failure(self):
        # dfe-infra writes it in the emit wrapper. A mount made another way has none.
        assert _contract("dfe-loader").pinned_ref is None

    def test_a_schema_that_is_not_json_is_reported_rather_than_ignored(self, tmp_path):
        app = tmp_path / "dfe-loader"
        app.mkdir()
        (app / contract.SCHEMA_FILE).write_text("not json")
        with pytest.raises(contract.ContractError, match="not readable"):
            contract.load_contract("dfe-loader", tmp_path)

    def test_the_env_var_names_the_directory(self, monkeypatch):
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(FIXTURES))
        assert contract.contract("dfe-loader").available is True

    def test_it_is_read_again_when_the_mount_moves_to_another_version(self, monkeypatch, tmp_path):
        # A ConfigMap mount: each file links through ..data, which is swapped in one rename.
        app = tmp_path / "dfe-loader"
        ids = {}
        for version in ("v1", "v2"):
            files = {
                contract.SCHEMA_FILE: {"$schema": f"draft-{version}"},
                contract.CAPABILITIES_FILE: [{"id": version}],
                contract.SOURCE_FILE: {"ref": f"ref-{version}"},
            }
            text = {name: json.dumps(body) for name, body in files.items()}
            (app / f"..{version}").mkdir(parents=True)
            for name, body in text.items():
                stored = app / f"..{version}" / name
                stored.write_text(body)
                os.utime(stored, ns=(1, 1))
            ids[version] = tuple(json.loads(body) for body in text.values())
        (app / "..data").symlink_to("..v1")
        for name in text:
            (app / name).symlink_to(Path("..data") / name)
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(tmp_path))

        def read():
            found = contract.contract("dfe-loader")
            return found.schema, found.capabilities, {"ref": found.pinned_ref}

        first = contract.contract("dfe-loader")
        assert read() == ids["v1"]
        assert contract.contract("dfe-loader") is first

        def swap(version: str) -> None:
            (app / "..next").symlink_to(version)
            (app / "..next").replace(app / "..data")

        swap("..v2")
        assert read() == ids["v2"]

        # Hard links keep the inode, size and mtime, so the path alone tells these apart.
        second = contract.contract("dfe-loader")
        (app / "..v3").mkdir()
        for name in text:
            (app / "..v3" / name).hardlink_to(app / "..v2" / name)
        swap("..v3")
        assert contract.contract("dfe-loader") is not second

    @pytest.mark.parametrize("name", [contract.CAPABILITIES_FILE, contract.SOURCE_FILE])
    def test_it_is_read_again_when_a_file_beside_the_schema_appears(
        self, monkeypatch, tmp_path, name
    ):
        app = tmp_path / "dfe-loader"
        app.mkdir()
        (app / contract.SCHEMA_FILE).write_text("{}")
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(tmp_path))
        first = contract.contract("dfe-loader")
        assert (first.capabilities, first.pinned_ref) == ([], None)

        (app / name).write_text('[{"id": "v1"}]' if "catalog" in name else '{"ref": "v1"}')

        found = contract.contract("dfe-loader")
        assert (found.capabilities, found.pinned_ref) == (
            ([{"id": "v1"}], None) if "catalog" in name else ([], "v1")
        )

    @pytest.mark.parametrize("moved", ["inode", "size", "mtime", "gone", "broken"])
    def test_it_is_read_again_when_a_file_changes_in_place(self, monkeypatch, tmp_path, moved):
        app = tmp_path / "dfe-loader"
        app.mkdir()
        schema = app / contract.SCHEMA_FILE
        schema.write_text('{"$schema": "one"}')
        os.utime(schema, ns=(1, 1))
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(tmp_path))
        assert contract.contract("dfe-loader").schema_version == "one"

        # Every change but its own leaves the stamp as it was.
        if moved == "inode":
            other = app / "other.json"
            other.write_text('{"$schema": "two"}')
            other.replace(schema)
        elif moved == "gone":
            schema.unlink()
        else:
            text = {"size": '{"$schema":  "two"}', "mtime": '{"$schema": "two"}', "broken": "{"}
            schema.write_text(text[moved])
        if moved != "gone":
            os.utime(schema, ns=(2, 2) if moved == "mtime" else (1, 1))

        for _ in range(2):
            if moved == "broken":
                with pytest.raises(contract.ContractError, match="not readable"):
                    contract.contract("dfe-loader")
            else:
                found = contract.contract("dfe-loader")
                assert (found.available, found.schema_version) == (
                    (False, None) if moved == "gone" else (True, "two")
                )
        schema.write_text('{"$schema": "three"}')
        assert contract.contract("dfe-loader").schema_version == "three"

    def test_the_conventional_mount_is_the_fallback(self, monkeypatch):
        monkeypatch.delenv(contract.CONTRACT_DIR_ENV, raising=False)
        assert contract.contract_root() == contract.DEFAULT_CONTRACT_DIR


class TestFlattening:
    @pytest.mark.parametrize("service", APPS)
    def test_the_leaf_count_is_what_the_app_declares(self, service):
        view = contract.resolve_config(_contract(service), {})
        assert len(view.fields) == LEAF_COUNTS[service]

    @pytest.mark.parametrize("service", APPS)
    def test_every_option_is_addressable_as_an_overlay_path(self, service):
        view = contract.resolve_config(_contract(service), {})
        assert all(f.path.startswith("config.") for f in view.fields)
        assert len({f.path for f in view.fields}) == len(view.fields)

    def test_a_section_is_not_itself_an_option(self):
        paths = {f.path for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert "config.clickhouse" not in paths
        assert "config.clickhouse.protocol" in paths

    def test_an_optional_block_expands_to_its_own_options(self):
        # `tls` is anyOf[TlsConfig, null]. One box holding an object is no use to
        # the console, and nothing else would ever show skip_verify.
        paths = {f.path for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert "config.clickhouse.tls.skip_verify" in paths

    def test_an_array_is_one_option_rather_than_its_elements(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.clickhouse.hosts"].type == "array"
        assert by_path["config.clickhouse.hosts"].default == ["localhost:8123"]

    def test_a_section_default_beats_the_defaults_of_its_fields(self):
        """An absent section takes its own default, and both reads of the config say so."""
        receiver = _contract("dfe-receiver")
        by_path = {f.path: f for f in contract.resolve_config(receiver, {}).fields}
        assert by_path["config.health.report_only"].default == ["circuit_breaker"]
        built = contract.config_defaults(receiver.schema)
        assert built["health"] == {"report_only": ["circuit_breaker"]}
        assert built["ingest_bindings"]["listeners"] == {}

    def test_the_defaults_are_the_callers_own_copy(self):
        loader = _contract("dfe-loader")
        contract.config_defaults(loader.schema)["kafka"]["librdkafka_overrides"]["a"] = "1"
        assert contract.config_defaults(loader.schema)["kafka"]["librdkafka_overrides"] == {}

    def test_a_rust_enum_is_offered_as_a_closed_set(self):
        # The apps spell an enum as a oneOf of consts, not as `enum`.
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.clickhouse.insert_format"].enum == ["rowbinary", "jsoneachrow"]

    def test_the_capability_catalogue_supplies_an_enum_the_schema_omits(self):
        loader = _contract("dfe-loader")
        schema = copy.deepcopy(loader.schema)
        del schema["$defs"]["ClickHouseConfig"]["properties"]["protocol"]["enum"]

        view = contract.resolve_config(dataclasses.replace(loader, schema=schema), {})

        by_path = {f.path: f for f in view.fields}
        assert by_path["config.clickhouse.protocol"].enum == ["http", "native"]

    @pytest.mark.parametrize(
        ("held", "shown"),
        [
            ([{"type": "string", "enum": ["public-rest"]}, {"$ref": "#/$defs/Spelt"}], "object"),
            ([{"type": "string"}, {"type": "array"}], "string"),
        ],
        ids=["a-name-or-a-mapping", "a-string-or-a-list"],
    )
    def test_an_optional_choice_of_types_shows_a_type(self, held, shown):
        """The console renders an option with no type as one line of text."""
        schema = {
            "type": "object",
            "properties": {"exception": {"anyOf": [{"$ref": "#/$defs/Held"}, {"type": "null"}]}},
            "$defs": {
                "Held": {"anyOf": held},
                "Spelt": {"type": "object", "properties": {"name": {"type": "string"}}},
            },
        }
        found = contract.AppContract(
            service="dfe-loader",
            available=True,
            source=contract.ContractSource.MOUNT,
            schema=schema,
        )
        (field,) = contract.resolve_config(found, {}).fields
        (option,) = contract.declared_options(found).values()
        assert (field.path, field.type) == ("config.exception", shown)
        assert (option.type, option.nullable) == (shown, True)
        assert contract.check_value(option, "public-rest") == ""


class TestSecrets:
    @pytest.mark.parametrize("service", APPS)
    def test_a_secret_never_carries_a_value_or_a_default(self, service):
        view = contract.resolve_config(_contract(service), {})
        secrets = [f for f in view.fields if f.secret]
        assert secrets, service
        assert all(f.value is None and f.default is None for f in secrets)

    @pytest.mark.parametrize("service", APPS)
    def test_the_redaction_placeholder_never_reaches_a_response(self, service):
        view = contract.resolve_config(_contract(service), {})
        assert REDACTED not in json.dumps([[f.default, f.value] for f in view.fields])

    def test_an_unmarked_password_is_still_a_secret(self):
        # dfe-receiver ships no secret marker at all, so the marker alone would hand
        # an operator's Kafka password back over the API.
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-receiver"), {}).fields}
        assert by_path["config.kafka.sasl.password"].secret is True

    def test_a_marked_secret_is_a_secret_whatever_it_is_called(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.clickhouse.password"].secret is True

    def test_a_list_of_tokens_is_a_secret_before_the_app_marks_it(self):
        # The shipped receiver marks nothing, and its bearer tokens are a list.
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-receiver"), {}).fields}
        assert by_path["config.server.auth.bearer.tokens"].secret is True

    @pytest.mark.parametrize(
        "path",
        [
            "config.server.auth.bearer.tokens",
            "config.server.auth.header_values",
            "config.otlp.auth.header_values",
        ],
    )
    def test_a_marker_on_a_list_s_items_hides_the_list(self, path):
        found = contract.load_contract("dfe-receiver", HELD)
        by_path = {f.path: f for f in contract.resolve_config(found, {}).fields}
        assert by_path[path].secret is True

    def test_a_marked_field_of_a_listed_object_is_masked_and_the_rest_shown(self):
        # Each accepted header carries a name and its marked values. The name is a
        # setting an operator needs, the values are the credential.
        found = contract.load_contract("dfe-receiver", HELD)
        overlay = {
            "config": {
                "server": {"auth": {"accepted_headers": [{"name": "x-key", "values": ["s3"]}]}}
            }
        }
        by_path = {f.path: f for f in contract.resolve_config(found, overlay).fields}
        headers = by_path["config.server.auth.accepted_headers"]
        assert (headers.secret, headers.is_set) == (False, True)
        assert headers.value == [{"name": "x-key", "values": [contract.REDACTED]}]

    def test_the_shipped_fetcher_s_connection_tokens_stay_hidden(self):
        # dfe-fetcher marks each connection's token inside the list, so the list
        # itself carried no marker and came back whole.
        overlay = {
            "config": {"sources": {"okta": {"connections": [{"token": "s3", "domain": "d"}]}}}
        }
        view = contract.resolve_config(_contract("dfe-fetcher"), overlay)
        connections = {f.path: f for f in view.fields}["config.sources.okta.connections"]
        assert connections.value == [{"token": contract.REDACTED, "domain": "d"}]
        assert "s3" not in json.dumps([[f.value, f.default] for f in view.fields])

    @pytest.mark.parametrize(
        ("path", "entry", "shown", "credential"),
        [
            (
                "config.sources.rest",
                {"url": "https://api.example", "topic": "t", "auth": {"token": "t-1"}},
                {"url": "https://api.example", "topic": "t", "auth": {"token": contract.REDACTED}},
                "t-1",
            ),
            (
                "config.sources.db",
                {"dialect": "postgres", "connection_string": "postgres://u:p@h/db"},
                {"dialect": "postgres", "connection_string": contract.REDACTED},
                "postgres://u:p@h/db",
            ),
        ],
    )
    def test_a_map_entry_shows_with_only_its_credential_fields_masked(
        self, path, entry, shown, credential
    ):
        # dfe-fetcher keys its REST and DB sources by name, and marks the credential
        # fields of each entry.
        found = contract.load_contract("dfe-fetcher", HELD)
        overlay: dict = {}
        set_path(overlay, path, {"primary": entry})
        field = {f.path: f for f in contract.resolve_config(found, overlay).fields}[path]
        assert field.secret is False
        assert field.value == {"primary": shown}
        assert credential not in json.dumps(field.value)

    def test_a_masked_map_entry_written_back_restores(self):
        found = contract.load_contract("dfe-fetcher", HELD)
        path = "config.sources.rest"
        stored: dict = {}
        set_path(stored, path, {"primary": {"url": "u", "auth": {"token": "t-1"}}})
        field = {f.path: f for f in contract.resolve_config(found, stored).fields}[path]
        assert contract.restore_masked_at(stored, path, field.value) == {
            "primary": {"url": "u", "auth": {"token": "t-1"}}
        }

    def test_a_masked_map_entry_moved_to_another_url_is_refused(self):
        """The token nests one mapping below the url it is sent to, and still holds it there."""
        found = contract.load_contract("dfe-fetcher", HELD)
        path = "config.sources.rest"
        stored: dict = {}
        set_path(stored, path, {"primary": {"url": "u", "auth": {"token": "t-1"}}})
        field = {f.path: f for f in contract.resolve_config(found, stored).fields}[path]
        edited = {"primary": {**field.value["primary"], "url": "u-2"}}
        with pytest.raises(contract.CredentialReentryError, match=r"primary changed url"):
            contract.restore_masked_at(stored, path, edited)

    @pytest.mark.parametrize("name", ["credential_secret", "private_key_secret"])
    @pytest.mark.parametrize(
        ("written", "shown"),
        [
            ("vault:kv/data/gh:token", "vault:kv/data/gh:token"),
            ("env:GH_TOKEN", "env:GH_TOKEN"),
            ("file:/run/secrets/gh", "file:/run/secrets/gh"),
            ("ghp-4471", contract.REDACTED),
            ("aws:prod/gh", contract.REDACTED),
            ("", ""),
        ],
    )
    def test_a_marked_secret_source_shows_a_reference_and_hides_a_literal(
        self, name, written, shown
    ):
        marked = {
            "type": ["string", "null"],
            "x-scalo-secret": True,
            "writeOnly": True,
            "default": None,
        }
        fields = {
            name: marked,
            "client_secret": marked,
            "connections": {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"type": "string"}, name: marked}},
            },
        }
        found = contract.AppContract(
            service="dfe-fetcher",
            available=True,
            source=contract.ContractSource.MOUNT,
            schema={
                "type": "object",
                "properties": {"github": {"type": "object", "properties": fields}},
            },
        )
        block = {
            name: written,
            "client_secret": "env:CS",
            "connections": [{"id": "a", name: written}],
        }
        overlay = {"config": {"github": block}}
        read = {f.path: f for f in contract.resolve_config(found, overlay).fields}
        assert (read[f"config.github.{name}"].value, read[f"config.github.{name}"].secret) == (
            shown,
            False,
        )
        assert read["config.github.connections"].value == [{"id": "a", name: shown}]
        assert read["config.github.client_secret"].secret is True
        assert contract.redact_overlay(found, overlay)["config"]["github"] == {
            name: shown,
            "client_secret": contract.REDACTED,
            "connections": [{"id": "a", name: shown}],
        }

    @pytest.mark.parametrize(("marked", "secret"), [(False, False), (True, True)])
    def test_a_definition_that_lists_itself_is_judged_and_ends(self, marked, secret):
        node: dict = {"type": "string"}
        if marked:
            node[contract.SECRET_MARKERS[0]] = True
        schema = {
            "type": "object",
            "properties": {"tree": {"type": "array", "items": {"$ref": "#/$defs/Node"}}},
            "$defs": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "label": node,
                        "children": {"type": "array", "items": {"$ref": "#/$defs/Node"}},
                    },
                }
            },
        }
        found = contract.AppContract(
            service="dfe-loader",
            available=True,
            source=contract.ContractSource.MOUNT,
            schema=schema,
        )
        overlay = {"config": {"tree": [{"label": "l-1", "children": [{"label": "l-2"}]}]}}
        (tree,) = contract.resolve_config(found, overlay).fields
        # The tree itself is not a credential. Only a marked label inside it is.
        assert tree.secret is False
        shown = contract.REDACTED if secret else None
        assert tree.value == [{"label": shown or "l-1", "children": [{"label": shown or "l-2"}]}]

    def test_a_non_secret_list_is_still_shown(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.clickhouse.hosts"].secret is False

    def test_an_undeclared_key_named_like_a_credential_is_masked(self):
        overlay = {"config": {"retired": {"password": "hunter2", "host": "h"}}}
        view = contract.resolve_config(_contract("dfe-loader"), overlay)
        assert {(u.path, u.value) for u in view.unknown} == {
            ("config.retired.password", contract.REDACTED),
            ("config.retired.host", "h"),
        }

    def test_a_written_secret_reports_that_it_is_set_without_saying_what(self):
        # A secret the chart does not supply: the loader's warehouse and Kafka
        # credentials arrive by env, so the overlay never governs those.
        overlay = {"config": {"geoip": {"auto_download": {"ipinfo_token": "hunter2"}}}}
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-loader"), overlay).fields
        }
        written = by_path["config.geoip.auto_download.ipinfo_token"]
        assert written.is_set is True
        assert written.value is None
        assert written.provenance == contract.Provenance.OVERLAY


class TestProvenance:
    def test_an_untouched_option_carries_the_app_default(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        field = by_path["config.batch_processing.max_chunk_size"]
        assert field.provenance == contract.Provenance.DEFAULT
        assert field.value == 10000
        assert field.is_set is False

    def test_a_written_option_reports_the_override_and_keeps_the_default(self):
        overlay = {"config": {"batch_processing": {"max_chunk_size": 5000}}}
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-loader"), overlay).fields
        }
        field = by_path["config.batch_processing.max_chunk_size"]
        assert field.provenance == contract.Provenance.OVERLAY
        assert (field.value, field.default, field.is_set) == (5000, 10000, True)

    def test_an_option_with_no_default_is_unset_rather_than_empty(self):
        view = contract.resolve_config(_contract("dfe-archiver"), {})
        unset = [f for f in view.fields if f.provenance == contract.Provenance.UNSET]
        assert unset
        assert all(f.value is None and f.default is None for f in unset)

    def test_the_one_key_the_loader_chart_bakes_is_chart_derived(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.clickhouse.protocol"].provenance == contract.Provenance.CHART

    def test_the_flat_env_families_the_loader_chart_sets(self):
        # Every var the loader Deployment sets, mapped to the path it outranks.
        view = contract.resolve_config(_contract("dfe-loader"), {})
        derived = {f.path for f in view.fields if f.provenance == contract.Provenance.CHART}
        assert {
            "config.transport",
            "config.grpc.listen",
            "config.grpc.listen_tls.profile",
            "config.grpc.listen_tls.cert_file",
            "config.grpc.listen_tls.key_file",
            "config.grpc.allow_insecure_transport",
            "config.kafka.brokers",
            "config.kafka.tls.enabled",
            "config.kafka.tls.trust",
            "config.kafka.tls.ca_paths",
            "config.kafka.sasl.username",
            "config.kafka.sasl.password",
            "config.kafka.sasl.mechanism",
            "config.clickhouse.hosts",
            "config.clickhouse.database",
            "config.clickhouse.username",
            "config.clickhouse.password",
            "config.clickhouse.protocol",
            "config.clickhouse.tls.enabled",
            "config.clickhouse.tls.profile",
            "config.clickhouse.tls.ca_paths",
            "config.routing.dlq.topic",
            "config.routing.dlq.mode",
        } == derived

    def test_the_paths_the_receiver_chart_sets(self):
        view = contract.resolve_config(_contract("dfe-receiver"), {})
        derived = {f.path for f in view.fields if f.provenance == contract.Provenance.CHART}
        assert {
            "config.kafka.brokers",
            "config.kafka.tls.enabled",
            "config.kafka.tls.trust",
            "config.kafka.tls.ca_paths",
            "config.kafka.sasl.username",
            "config.kafka.sasl.password",
            "config.kafka.sasl.mechanism",
            "config.loader.transport",
            "config.loader.grpc_tls.trust",
            "config.loader.grpc_tls.ca_paths",
            "config.grpc.enabled",
            "config.grpc.bind_address",
            "config.buffer.memory_limit",
            "config.buffer.spillover.enabled",
            "config.buffer.spillover.path",
            "config.routing.dlq.enabled",
            "config.routing.dlq.topic",
            "config.routing.dlq.mode",
            "config.server.max_body_size",
            *RECEIVER_LISTENERS,
        } == derived

    def test_a_listener_address_names_the_contract_port_it_binds(self):
        # The Service and the probes use the contract's port, so a moved
        # address takes the listener off it.
        assert contract.chart_supplier("dfe-receiver", "config.server.bind_address", {}) == (
            "contract port http"
        )
        assert "contract port http" not in contract.chart_env_names("dfe-receiver", {})

    @pytest.mark.parametrize("service", APPS)
    def test_every_path_the_deployment_owns_is_one_the_app_declares(self, service):
        # A path the schema does not carry never matches a field, so a typo
        # would leave the option writable while the deployment shadows it.
        declared = contract.declared_options(_contract(service))
        owned = catalogue.APP_CATALOGUE[service].deployment_owned
        assert sorted(set(owned) - set(declared)) == []

    @pytest.mark.parametrize(
        ("path", "value", "supplier"),
        [
            ("grpc.enabled", False, "configOverrides.grpc.enabled"),
            ("grpc.bind_address", "127.0.0.1:1", "configOverrides.grpc.bind_address"),
            ("buffer.memory_limit", 1234, "configOverrides.buffer.memory_limit"),
            ("buffer.spillover.enabled", True, "configOverrides.buffer.spillover.enabled"),
            ("buffer.spillover.path", "/overlay/spool", "configOverrides.buffer.spillover.path"),
        ],
    )
    def test_what_the_receiver_configmap_merges_over_the_overlay_is_the_chart_s(
        self, path, value, supplier
    ):
        # configOverrides merges over the overlay's config, so a write is shadowed.
        overlay: dict = {"config": {}}
        set_path(overlay["config"], path, value)
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-receiver"), overlay).fields
        }

        assert by_path[f"config.{path}"].provenance == contract.Provenance.CHART
        assert contract.chart_supplier("dfe-receiver", f"config.{path}", overlay) == supplier
        assert supplier not in contract.chart_env_names("dfe-receiver", overlay)

    def test_the_receiver_s_loader_transport_is_the_chart_s_over_the_overlay(self):
        # The direct profiles set grpc in configOverrides, which merges over the overlay.
        overlay = {"config": {"loader": {"transport": "kafka"}}}
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-receiver"), overlay).fields
        }

        assert by_path["config.loader.transport"].provenance == contract.Provenance.CHART
        assert contract.chart_supplier("dfe-receiver", "config.loader.transport", overlay) == (
            "configOverrides.loader.transport"
        )
        names = contract.chart_env_names("dfe-receiver", overlay)
        assert "configOverrides.loader.transport" not in names

    def test_the_receiver_s_loader_address_and_default_destination_are_the_overlay_s(self):
        # The configmap renders each only where the overlay has none.
        endpoint = "http://loader.example:6000"
        overlay = {
            "config": {"loader": {"grpc_endpoint": endpoint}, "destinations": {"default": "bus"}}
        }
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-receiver"), overlay).fields
        }

        grpc_endpoint = by_path["config.loader.grpc_endpoint"]
        default = by_path["config.destinations.default"]
        assert (grpc_endpoint.provenance, grpc_endpoint.value) == (
            contract.Provenance.OVERLAY,
            endpoint,
        )
        assert (default.provenance, default.value) == (contract.Provenance.OVERLAY, "bus")
        for path in ("config.loader.grpc_endpoint", "config.destinations.default"):
            assert contract.chart_supplier("dfe-receiver", path, overlay) is None

    def test_the_flat_env_families_the_fetcher_chart_sets(self):
        view = contract.resolve_config(_contract("dfe-fetcher"), {})
        derived = {f.path for f in view.fields if f.provenance == contract.Provenance.CHART}
        assert {
            "config.kafka.tls.enabled",
            "config.kafka.tls.trust",
            "config.kafka.tls.ca_paths",
            "config.kafka.sasl.username",
            "config.kafka.sasl.password",
            "config.kafka.sasl.mechanism",
            "config.dlq.enabled",
            "config.dlq.mode",
            "config.dlq.kafka.common_topic",
            "config.dlq.kafka.routing",
            "config.ingest.bind_address",
            "config.extractors.vector.grpc_bind_address",
        } == derived

    def test_the_flat_env_families_the_archiver_chart_sets(self):
        # The archiver reads its own bare KAFKA_*/ARCHIVER_*/S3_*/DLQ_* names,
        # not the DFE_ARCHIVER_* family the other apps use.
        view = contract.resolve_config(_contract("dfe-archiver"), {})
        derived = {f.path for f in view.fields if f.provenance == contract.Provenance.CHART}
        assert {
            "config.transport",
            "config.grpc.listen",
            "config.grpc.listen_tls.profile",
            "config.grpc.listen_tls.cert_file",
            "config.grpc.listen_tls.key_file",
            "config.grpc.allow_insecure_transport",
            "config.archive.allow_insecure_transport",
            "config.kafka.brokers",
            "config.kafka.security_protocol",
            "config.kafka.sasl_username",
            "config.kafka.sasl_password",
            "config.kafka.tls.ca_paths",
            "config.kafka.tls.trust",
            "config.kafka.sasl_mechanism",
            "config.buffer.spool_dir",
            "config.dlq.enabled",
            "config.dlq.mode",
            "config.dlq.kafka.common_topic",
            "config.dlq.kafka.routing",
        } == derived

    @pytest.mark.parametrize(
        ("path", "gate"),
        [
            ("config.archive.destination", "archive.localPath"),
            ("config.archive.s3.endpoint", "s3.endpoint"),
            ("config.archive.s3.bucket", "s3.bucket"),
        ],
    )
    def test_the_archive_target_is_the_overlay_s_until_the_deployment_names_one(self, path, gate):
        # The env var renders empty, which the app reads as unset, until the value is set.
        assert contract.chart_supplier("dfe-archiver", path, {}) is None
        overlay: dict = {}
        set_path(overlay, gate, "s3://elsewhere")
        assert contract.chart_supplier("dfe-archiver", path, overlay)

    def test_no_chart_means_nothing_is_the_deployment_s(self):
        # On Compose the deployment's base config sits under the overlay.
        assert contract.chart_supplier("dfe-loader", "config.kafka.brokers", {}) is not None
        path = "config.kafka.brokers"
        assert contract.chart_supplier("dfe-loader", path, {}, chart_deployed=False) is None
        assert contract.chart_env_names("dfe-loader", {}, chart_deployed=False) == {}
        view = contract.resolve_config(_contract("dfe-loader"), {}, chart_deployed=False)
        assert [f.path for f in view.fields if f.provenance == contract.Provenance.CHART] == []

    def test_what_supplies_a_chart_path_is_named(self):
        # A refused write has to say what to change instead of the overlay.
        assert contract.chart_supplier("dfe-receiver", "config.kafka.brokers", {}) == (
            "DFE_RECEIVER_KAFKA_BROKERS"
        )
        assert contract.chart_supplier("dfe-loader", "config.batch_processing.format", {}) is None

    def test_the_archiver_topic_filter_is_the_overlay_s(self):
        # Nothing in the deployment sets KAFKA_TOPIC_INCLUDE, and it is an idle_when path.
        assert contract.chart_supplier("dfe-archiver", "config.kafka.topic_include", {}) is None

    def test_an_app_the_manifest_does_not_list_owns_nothing(self):
        assert contract.chart_supplier("dfe-no-such-app", "config.kafka.brokers", {}) is None
        assert contract.chart_env_names("dfe-no-such-app", {}) == {}

    def test_a_caller_with_no_overlay_says_so(self):
        # A missing overlay is not an empty one: the gated paths turn on its values.
        with pytest.raises(TypeError):
            contract.chart_supplier("dfe-receiver", "config.kafka.brokers")  # ty: ignore[missing-argument]
        with pytest.raises(TypeError):
            contract.chart_env_names("dfe-loader")  # ty: ignore[missing-argument]

    def test_the_env_names_a_chart_sets_are_available_as_data(self):
        # What an extraEnv key is compared against, so the name is a key rather
        # than something to read out of the supplier string.
        names = contract.chart_env_names("dfe-loader", {})
        assert names["DFE_LOADER_KAFKA_BROKERS"] == "config.kafka.brokers"
        assert "DFE_LOADER_HOUSE_KEY" not in names

    def test_a_values_path_is_not_an_env_name(self):
        # The transforms take three paths from configOverrides, which names no
        # variable an operator could shadow.
        names = contract.chart_env_names("dfe-transform-vrl", {})
        assert "configOverrides.source.transport" not in names
        assert names[_env("dfe-transform-vrl", "SOURCE_BROKERS")] == "config.source.brokers"

    def test_the_chart_wins_over_an_overlay_key_it_overrides(self):
        # The deployment decides it, so reporting the overlay would tell the
        # console an operator governs a value the chart replaces.
        overlay = {"config": {"clickhouse": {"protocol": "native"}}}
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-loader"), overlay).fields
        }
        assert by_path["config.clickhouse.protocol"].provenance == contract.Provenance.CHART

    @pytest.mark.parametrize(
        ("service", "own"),
        [
            ("dfe-transform-vrl", {"config.source.tls.enabled", "config.sink.tls.enabled"}),
            (
                "dfe-transform-vector",
                {
                    "config.vector.data_dir",
                    "config.source.tls.enabled",
                    "config.sink.tls.enabled",
                },
            ),
        ],
    )
    def test_the_transform_families_the_chart_derives(self, service, own):
        view = contract.resolve_config(_contract(service), {})
        derived = {f.path for f in view.fields if f.provenance == contract.Provenance.CHART}
        assert {
            "config.source.transport",
            "config.sink.transport",
            "config.source.listen",
            "config.source.allow_insecure_transport",
            "config.source.listen_tls.profile",
            "config.source.listen_tls.cert_file",
            "config.source.listen_tls.key_file",
            "config.sink.endpoint_tls.trust",
            "config.sink.endpoint_tls.ca_paths",
            "config.source.tls.trust",
            "config.source.tls.ca_paths",
            "config.sink.tls.trust",
            "config.sink.tls.ca_paths",
            "config.source.brokers",
            "config.sink.brokers",
            "config.source.group_id",
            "config.source.sasl.username",
            "config.source.sasl.password",
            "config.sink.sasl.username",
            "config.sink.sasl.password",
            "config.source.sasl.mechanism",
            "config.sink.sasl.mechanism",
            *own,
        } == derived

    @pytest.mark.parametrize("service", ["dfe-transform-vrl", "dfe-transform-vector"])
    def test_one_name_carries_the_broker_s_mechanism_to_both_endpoints(self, service):
        # The chart mounts the Kafka Secret's sasl.mechanism, so an overlay value
        # for either endpoint is one the deployment replaces.
        for path in ("config.source.sasl.mechanism", "config.sink.sasl.mechanism"):
            assert contract.chart_supplier(service, path, {}) == _env(
                service, "KAFKA_SASL_MECHANISM"
            )

    @pytest.mark.parametrize("service", ["dfe-transform-vrl", "dfe-transform-vector"])
    def test_the_transforms_directory_is_the_deployment_s_once_files_are_written(self, service):
        # The env var renders empty, which the app reads as unset, until the set holds a file.
        path = "config.transforms.dir"
        assert contract.chart_supplier(service, path, {}) is None
        empty = {"fileSets": {"transforms": {"files": []}}}
        assert contract.chart_supplier(service, path, empty) is None
        written = {"fileSets": {"transforms": {"files": [{"name": "a", "content": ""}]}}}
        assert contract.chart_supplier(service, path, written) == _env(service, "TRANSFORMS_DIR")
        by_path = {f.path: f for f in contract.resolve_config(_contract(service), written).fields}
        assert by_path[path].provenance == contract.Provenance.CHART

    @pytest.mark.parametrize("service", ["dfe-transform-vrl", "dfe-transform-vector"])
    def test_the_topics_are_the_overlay_s_until_the_chart_is_given_its_own(self, service):
        # The chart renders the topic env vars only inside a `with` on kafka.sourceTopic
        # and kafka.destTopic, both empty by default, so by default the app reads
        # the topics the engine wrote into its config file.
        overlay = {"config": {"source": {"topics": ["auth_land"]}, "sink": {"topic": "auth_load"}}}
        by_path = {f.path: f for f in contract.resolve_config(_contract(service), overlay).fields}

        assert by_path["config.sink.topic"].provenance == contract.Provenance.OVERLAY
        assert by_path["config.sink.topic"].value == "auth_load"
        assert by_path["config.source.topics"].provenance == contract.Provenance.OVERLAY
        assert contract.chart_supplier(service, "config.sink.topic", overlay) is None
        assert _env(service, "SINK_TOPIC") not in contract.chart_env_names(service, overlay)

    @pytest.mark.parametrize("service", ["dfe-transform-vrl", "dfe-transform-vector"])
    def test_a_topic_the_chart_is_given_is_the_chart_s(self, service):
        overlay = {
            "kafka": {"sourceTopic": "auth_land", "destTopic": "auth_load"},
            "config": {"sink": {"topic": "ignored"}},
        }
        by_path = {f.path: f for f in contract.resolve_config(_contract(service), overlay).fields}

        assert by_path["config.sink.topic"].provenance == contract.Provenance.CHART
        assert by_path["config.source.topics"].provenance == contract.Provenance.CHART
        assert contract.chart_supplier(service, "config.sink.topic", overlay) == (
            _env(service, "SINK_TOPIC")
        )
        assert contract.chart_env_names(service, overlay)[_env(service, "SINK_TOPIC")] == (
            "config.sink.topic"
        )

    @pytest.mark.parametrize("service", ["dfe-transform-vrl", "dfe-transform-vector"])
    def test_the_loader_endpoint_is_the_overlay_s(self, service):
        # The configmap renders its own loader address only where the overlay has
        # none, so the routing compiler's endpoint, or an operator's, is what the app dials.
        endpoint = "http://loader.example:6000"
        overlay = {"config": {"sink": {"endpoint": endpoint}}}
        by_path = {f.path: f for f in contract.resolve_config(_contract(service), overlay).fields}

        field = by_path["config.sink.endpoint"]
        assert (field.provenance, field.value) == (contract.Provenance.OVERLAY, endpoint)
        assert contract.chart_supplier(service, "config.sink.endpoint", overlay) is None

    def test_an_empty_chart_value_leaves_the_topic_the_overlay_s(self):
        # Helm's `with` skips an empty string, which is the chart's own default.
        overlay = {"kafka": {"destTopic": ""}}
        by_path = {
            f.path: f
            for f in contract.resolve_config(_contract("dfe-transform-vrl"), overlay).fields
        }

        assert by_path["config.sink.topic"].provenance != contract.Provenance.CHART

    def test_a_path_outside_the_table_is_the_overlay_s(self):
        # The table is data: a path nothing names in it is an operator's to write.
        overlay = {"config": {"batch_processing": {"max_chunk_size": 5000}}}
        by_path = {
            f.path: f for f in contract.resolve_config(_contract("dfe-loader"), overlay).fields
        }
        written = by_path["config.batch_processing.max_chunk_size"]
        assert written.provenance == contract.Provenance.OVERLAY


class TestUnknownKeys:
    def test_an_overlay_key_the_contract_does_not_declare_comes_back(self):
        overlay = {"config": {"retired_section": {"setting": "value"}}}
        view = contract.resolve_config(_contract("dfe-loader"), overlay)
        assert [(u.path, u.value) for u in view.unknown] == [
            ("config.retired_section.setting", "value")
        ]

    def test_a_declared_key_is_not_unknown(self):
        overlay = {"config": {"batch_processing": {"max_chunk_size": 5000}}}
        assert contract.resolve_config(_contract("dfe-loader"), overlay).unknown == []

    def test_writing_a_declared_array_is_not_unknown(self):
        # flatten indexes list items, so hosts[0] has to resolve back to hosts.
        overlay = {"config": {"clickhouse": {"hosts": ["ch-0:8123", "ch-1:8123"]}}}
        assert contract.resolve_config(_contract("dfe-loader"), overlay).unknown == []

    def test_chart_values_outside_the_config_block_are_not_config(self):
        # replicaCount and image.tag are the scaling and values routes' business.
        overlay = {"replicaCount": 3, "image": {"tag": "v1.2.3"}}
        assert contract.resolve_config(_contract("dfe-loader"), overlay).unknown == []

    def test_with_no_contract_every_overlay_key_is_unknown(self, tmp_path):
        overlay = {"config": {"clickhouse": {"database": "dfe"}}}
        view = contract.resolve_config(contract.load_contract("dfe-loader", tmp_path), overlay)
        assert view.available is False
        assert view.fields == []
        assert [u.path for u in view.unknown] == ["config.clickhouse.database"]


class TestCustomEnvKeys:
    def test_an_extra_env_key_is_reported_apart_from_the_unknown_block(self):
        overlay = {"extraEnv": {"DFE_LOADER_HOUSE_STYLE": "kept"}}
        view = contract.resolve_config(_contract("dfe-loader"), overlay)
        assert [(c.path, c.value) for c in view.custom] == [
            ("extraEnv.DFE_LOADER_HOUSE_STYLE", "kept")
        ]
        assert view.unknown == []

    def test_a_custom_key_named_like_a_credential_reports_no_value(self):
        overlay = {"extraEnv": {"DFE_LOADER_S3_SECRET": "s3", "DFE_LOADER_HOUSE_STYLE": "kept"}}
        view = contract.resolve_config(_contract("dfe-loader"), overlay)
        assert [(c.path, c.value) for c in view.custom] == [
            ("extraEnv.DFE_LOADER_HOUSE_STYLE", "kept"),
            ("extraEnv.DFE_LOADER_S3_SECRET", contract.REDACTED),
        ]

    @pytest.mark.parametrize(
        "name",
        [
            "DFE_LOADER_KAFKA_SASL_PASSWORD",
            "GITHUB_TOKEN",
            "OAUTH_CLIENT_SECRET",
            "S3_API_KEY",
            "S3_SECRET_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "MAXMIND_LICENSE_KEY",
            "SIGNING_PRIVATE_KEY",
            "TOKEN",
            "RECEIVER_BEARER_TOKENS",
        ],
    )
    def test_an_environment_name_ending_in_a_credential_word_is_secret(self, name):
        assert contract.secret_env_name(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "DFE_LOADER_HOUSE_STYLE",
            "TOKEN_URL",
            "SECRET_SOURCE",
            "KEYCLOAK_REALM",
            "MONKEY",
            "DFE_LOADER_HOUSE_KEY",
            "KAFKA_PARTITION_KEY",
            "KEY",
        ],
    )
    def test_a_name_that_only_contains_one_is_not(self, name):
        assert contract.secret_env_name(name) is False

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("api_key", ""),
            ("private_key", ""),
            ("secret_access_key", "s3"),
            ("service_account_key", "gcp"),
            ("maxmind_license_key", "auto_download"),
            ("key", "tls"),
            ("key", "client_auth"),
            ("integration_key", "duo"),
        ],
    )
    def test_a_qualified_key_is_a_secret(self, name, section):
        assert contract.secret_name(name, section) is True

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("key", "routing"),
            ("key", ""),
            ("partition_key", "sink"),
            ("routing_key", ""),
            ("key_field", "sink"),
            ("key", "field_mapping"),
        ],
    )
    def test_a_key_nothing_qualifies_is_not(self, name, section):
        assert contract.secret_name(name, section) is False

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("auth_token", "ingest"),
            ("sasl_password", "kafka"),
            ("aws_session_token", "sasl"),
            ("client_secret", "azure"),
            ("oauth_client_secret", "sasl"),
            ("bearer_tokens", "auth"),
        ],
    )
    def test_a_config_key_ending_in_a_credential_word_is_secret(self, name, section):
        # dfe-fetcher's ingest.auth_token carries no marker, so its name is all there is.
        assert contract.secret_name(name, section) is True

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("credential_secret", "github"),
            ("private_key_secret", "salesforce"),
            ("key_secret", "tls"),
            ("ca_secret", "tls"),
            ("cert_secret", "tls"),
            ("config_secret", ""),
            ("secret_source", "bearer"),
            ("token_url_override", "gcp"),
        ],
    )
    def test_a_secret_source_or_a_name_that_only_contains_one_is_not(self, name, section):
        # A secret source holds a provider:path:key spec, which an operator needs to see.
        assert contract.secret_name(name, section) is False

    def test_an_app_with_no_custom_env_reports_none(self):
        assert contract.resolve_config(_contract("dfe-loader"), {}).custom == []

    @pytest.mark.parametrize("name", ["DFE_X", "A", "DFE_LOADER_HOUSE_KEY", "X9_Y"])
    def test_an_environment_name_is_accepted(self, name):
        assert contract.ENV_NAME.match(name)

    @pytest.mark.parametrize("name", ["lower", "9LEADING", "_LEADING", "HAS-DASH", "HAS.DOT", ""])
    def test_anything_else_is_not_an_environment_name(self, name):
        assert not contract.ENV_NAME.match(name)

    def test_an_environment_value_is_one_scalar(self):
        assert contract.check_env_value("plain") == ""
        assert contract.check_env_value(7) == ""
        assert "not a list or a mapping" in contract.check_env_value(["a"])
        assert "not a list or a mapping" in contract.check_env_value({"a": 1})

    @pytest.mark.parametrize("mark", ["\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
    def test_an_environment_value_ends_only_at_a_newline(self, mark):
        value = f"x{mark}A=true"
        assert contract.check_env_value(value) == ""
        assert contract.compose_env({"A": "false", "Z": value}) == {"A": "false", "Z": value}

    @pytest.mark.parametrize(
        ("written", "read"),
        [
            ("' true '", " true "),
            (" true\xa0", "true"),
            ("true\x1c", "true\x1c"),
            ("it's", "it's"),
        ],
    )
    def test_an_environment_value_reads_as_compose_reads_it(self, written, read):
        assert contract.compose_env({"A": written}) == {"A": read}

    def test_a_line_break_would_be_a_second_key(self):
        assert "second key" in contract.check_env_value("one\nTWO=smuggled")


class TestJudgingAWrite:
    def _option(self, service: str, path: str) -> contract.DeclaredOption:
        return contract.declared_options(_contract(service))[path]

    def test_every_declared_option_is_judgeable(self):
        options = contract.declared_options(_contract("dfe-loader"))
        assert len(options) == LEAF_COUNTS["dfe-loader"]
        assert all(path.startswith("config.") for path in options)

    def test_a_value_of_the_declared_type_is_accepted(self):
        option = self._option("dfe-loader", "config.batch_processing.max_chunk_size")
        assert contract.check_value(option, 5000) == ""

    def test_a_value_of_the_wrong_type_says_which_type_it_takes(self):
        option = self._option("dfe-loader", "config.batch_processing.max_chunk_size")
        reason = contract.check_value(option, "lots")
        assert "takes integer, not string" in reason

    def test_a_bool_is_not_an_integer(self):
        # Python's bool is an int, so an unguarded check writes `true` as 1.
        option = self._option("dfe-loader", "config.batch_processing.max_chunk_size")
        assert "not boolean" in contract.check_value(option, True)

    def test_a_rust_enum_refuses_a_branch_it_does_not_declare(self):
        # The apps spell an enum as a oneOf of consts, which is the only closed
        # set most of them carry.
        option = self._option("dfe-loader", "config.clickhouse.insert_format")
        assert contract.check_value(option, "rowbinary") == ""
        assert "takes one of" in contract.check_value(option, "csv")

    def test_the_catalogue_s_enum_refuses_what_the_schema_would_accept(self):
        # The schema calls protocol a plain string. Only the capability catalogue
        # says which two values the app actually takes.
        option = self._option("dfe-loader", "config.clickhouse.protocol")
        assert contract.check_value(option, "http") == ""
        assert "takes one of" in contract.check_value(option, "native-ish")

    def test_a_nullable_option_takes_a_null_and_a_plain_one_does_not(self):
        nullable = self._option("dfe-loader", "config.kafka.topic_regex")
        assert nullable.nullable is True
        assert contract.check_value(nullable, None) == ""
        plain = self._option("dfe-loader", "config.batch_processing.max_chunk_size")
        assert "does not accept a null" in contract.check_value(plain, None)

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            (
                {"name": "protocol", "enum_values": ["http", "native"]},
                {"clickhouse.protocol": ["http", "native"]},
            ),
            (
                {
                    "name": "protocol",
                    "enum_values": ["http"],
                    "schema_path": "sink.clickhouse.protocol",
                },
                {"sink.clickhouse.protocol": ["http"]},
            ),
            ({"name": "format", "enum_values": ["csv"], "schema_path": "tables[].format"}, {}),
            ({"name": "level", "enum_values": ["info"], "schema_path": "outputs{}.levels[]"}, {}),
            ({"name": "protocol", "enum_values": []}, {}),
            ({"name": "protocol"}, {}),
            ({"name": "include", "suggested_values": ["repos", "issues"]}, {}),
            (
                {
                    "name": "protocol",
                    "enum_values": ["http"],
                    "suggested_values": ["native"],
                },
                {"clickhouse.protocol": ["http"]},
            ),
        ],
        ids=[
            "name-path",
            "schema-path-wins",
            "array-path-skipped",
            "map-path-skipped",
            "empty-enum",
            "no-enum",
            "suggestions-constrain-nothing",
            "enum-ignores-suggestions",
        ],
    )
    def test_a_catalogue_enum_keys_on_its_schema_path(self, spec, expected):
        capabilities = [{"name": "clickhouse", "fields": [spec]}]
        assert contract.catalogue_enums(capabilities) == expected

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            (
                {"name": "include", "suggested_values": ["repos", "issues"]},
                {"clickhouse.include": ["repos", "issues"]},
            ),
            (
                {
                    "name": "include",
                    "suggested_values": ["repos"],
                    "schema_path": "sources.github.include",
                },
                {"sources.github.include": ["repos"]},
            ),
            ({"name": "include", "suggested_values": ["a"], "schema_path": "tables[].kind"}, {}),
            ({"name": "include", "suggested_values": ["a"], "schema_path": "levels{}.kind"}, {}),
            ({"name": "include", "suggested_values": []}, {}),
            ({"name": "include"}, {}),
            ({"name": "protocol", "enum_values": ["http"]}, {}),
            (
                {"name": "include", "enum_values": ["http"], "suggested_values": ["native"]},
                {"clickhouse.include": ["native"]},
            ),
            (
                {"name": "include", "suggested_values": ["repos", 3, None]},
                {"clickhouse.include": ["repos"]},
            ),
            ({"name": "include", "suggested_values": [3, None]}, {}),
        ],
        ids=[
            "name-path",
            "schema-path-wins",
            "array-path-skipped",
            "map-path-skipped",
            "empty-list",
            "no-suggestions",
            "enum-offers-none",
            "enum-does-not-hide-them",
            "non-strings-dropped",
            "only-non-strings",
        ],
    )
    def test_a_catalogue_suggestion_keys_like_an_enum_and_only_from_suggested_values(
        self, spec, expected
    ):
        capabilities = [{"name": "clickhouse", "fields": [spec]}]
        assert contract.catalogue_suggestions(capabilities) == expected

    def test_a_suggestion_nests_under_its_children_like_an_enum(self):
        capabilities = [
            {
                "name": "github",
                "fields": [],
                "children": [
                    {"name": "issues", "fields": [{"name": "state", "suggested_values": ["open"]}]}
                ],
            }
        ]
        assert contract.catalogue_suggestions(capabilities) == {"github.issues.state": ["open"]}

    def test_a_suggested_option_is_reported_open_and_takes_any_string(self, tmp_path):
        mount = write_mount(tmp_path, "dfe-loader", widget_field(suggested_values=["fast", "slow"]))
        found = contract.load_contract("dfe-loader", mount)

        reported = {f.path: f for f in contract.resolve_config(found, {}).fields}
        assert reported["config.widget.mode"].suggestions == ["fast", "slow"]
        assert reported["config.widget.mode"].enum is None

        option = contract.declared_options(found)["config.widget.mode"]
        assert contract.check_value(option, "slow") == ""
        assert contract.check_value(option, "something else entirely") == ""
        assert "takes string, not integer" in contract.check_value(option, 7)

    def test_an_option_the_catalogue_offers_nothing_for_reports_none(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.clickhouse.hosts"].suggestions is None

    def test_an_array_takes_a_list(self):
        option = self._option("dfe-loader", "config.clickhouse.hosts")
        assert contract.check_value(option, ["ch-0:8123"]) == ""
        assert "takes array" in contract.check_value(option, "ch-0:8123")

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("/etc/ssl/ca.pem", ""),
            (["/etc/ssl/ca.pem", "/etc/ssl/extra.pem"], ""),
            ([], ""),
            (5, "takes string or array, not integer"),
            (True, "takes string or array, not boolean"),
            ({"path": "/etc/ssl/ca.pem"}, "takes string or array, not object"),
            (None, "does not accept a null"),
        ],
    )
    def test_a_string_or_list_option_takes_either(self, value, reason):
        # scalo's ca_paths is one path or a list of them, as anyOf [string, array].
        option = self._option("dfe-loader", "config.kafka.tls.ca_paths")
        got = contract.check_value(option, value)
        assert (reason in got) if reason else got == ""


class TestProtectedPaths:
    def test_the_policy_decides_which_paths_are_protected(self):
        view = contract.resolve_config(
            _contract("dfe-loader"),
            {},
            is_protected=lambda path: path == "config.clickhouse.hosts",
        )
        protected = [f.path for f in view.fields if f.protected]
        assert protected == ["config.clickhouse.hosts"]


class TestHeldAcknowledgements:
    """The overlay route judges a write against the mounted schema, so it takes the key as is."""

    @pytest.mark.parametrize(("service", "block"), HOLDING_BLOCKS)
    def test_the_key_is_a_declared_boolean(self, service, block):
        options = contract.declared_options(contract.load_contract(service, HELD))
        option = options[f"config.{block}.acknowledgements.enabled"]
        assert option.type == "boolean"

    @pytest.mark.parametrize(("service", "block"), HOLDING_BLOCKS)
    def test_turning_it_off_is_accepted_and_anything_else_is_not(self, service, block):
        options = contract.declared_options(contract.load_contract(service, HELD))
        option = options[f"config.{block}.acknowledgements.enabled"]
        assert contract.check_value(option, False) == ""
        assert "takes boolean" in contract.check_value(option, "off")

    @pytest.mark.parametrize(("service", "block"), HOLDING_BLOCKS)
    def test_an_untouched_block_holds_by_default(self, service, block):
        found = contract.load_contract(service, HELD)
        by_path = {f.path: f for f in contract.resolve_config(found, {}).fields}
        held = by_path[f"config.{block}.acknowledgements.enabled"]
        assert (held.value, held.provenance) == (True, contract.Provenance.DEFAULT)

    @pytest.mark.parametrize(("service", "block"), HOLDING_BLOCKS)
    def test_a_written_false_is_the_overlay_s(self, service, block):
        found = contract.load_contract(service, HELD)
        overlay: dict = {}
        set_path(overlay, f"config.{block}.acknowledgements.enabled", False)
        view = contract.resolve_config(found, overlay)
        held = {f.path: f for f in view.fields}[f"config.{block}.acknowledgements.enabled"]
        assert (held.value, held.provenance) == (False, contract.Provenance.OVERLAY)
        assert view.unknown == []

    @pytest.mark.parametrize(("service", "block"), HOLDING_BLOCKS)
    def test_no_chart_supplies_it(self, service, block):
        # A chart-derived path is refused on write. This one is the operator's.
        path = f"config.{block}.acknowledgements.enabled"
        assert contract.chart_supplier(service, path, {}) is None


class TestRedactingTheOverlay:
    """What the values route hands back: the overlay as written, less its credentials."""

    OVERLAY = {
        "deploy": {"service": "dfe-receiver", "instance": "default"},
        "config": {
            "server": {
                "request_timeout_ms": 30000,
                "auth": {
                    "mode": "bearer",
                    "bearer": {"tokens": ["tok-1", "tok-2"], "secret_source": None},
                    "accepted_headers": [{"name": "x-api-key", "values": ["hv-1"]}],
                    "header_values": ["legacy-1"],
                },
            },
            "kafka": {"sasl": {"username": "dfe", "password": "kafka-pw"}},
            "retired": {"api_key": "old-key"},
        },
        "extraEnv": {
            "DFE_RECEIVER_HOUSE_STYLE": "kept",
            "DFE_RECEIVER_KAFKA_SASL_PASSWORD": "env-pw",
            "S3_API_KEY": "env-key",
        },
    }

    def _redacted(self, root: Path = HELD) -> dict:
        return contract.redact_overlay(
            contract.load_contract("dfe-receiver", root), json.loads(json.dumps(self.OVERLAY))
        )

    def test_bearer_tokens_are_masked_one_for_one(self):
        auth = self._redacted()["config"]["server"]["auth"]
        assert auth["bearer"]["tokens"] == [contract.REDACTED, contract.REDACTED]

    def test_a_header_keeps_its_name_and_loses_its_values(self):
        auth = self._redacted()["config"]["server"]["auth"]
        assert auth["accepted_headers"] == [{"name": "x-api-key", "values": [contract.REDACTED]}]
        assert auth["header_values"] == [contract.REDACTED]

    def test_an_unmarked_password_is_masked_by_its_name(self):
        assert self._redacted()["config"]["kafka"]["sasl"] == {
            "username": "dfe",
            "password": contract.REDACTED,
        }

    def test_an_undeclared_key_named_like_a_credential_is_masked(self):
        assert self._redacted()["config"]["retired"] == {"api_key": contract.REDACTED}

    def test_an_environment_credential_is_masked_by_its_name(self):
        assert self._redacted()["extraEnv"] == {
            "DFE_RECEIVER_HOUSE_STYLE": "kept",
            "DFE_RECEIVER_KAFKA_SASL_PASSWORD": contract.REDACTED,
            "S3_API_KEY": contract.REDACTED,
        }

    def test_everything_else_comes_back_as_written(self):
        redacted = self._redacted()
        assert redacted["deploy"] == self.OVERLAY["deploy"]
        assert redacted["config"]["server"]["request_timeout_ms"] == 30000
        assert redacted["config"]["server"]["auth"]["bearer"]["secret_source"] is None

    def test_no_credential_survives_anywhere_in_it(self):
        text = json.dumps(self._redacted())
        for credential in (
            "tok-1",
            "tok-2",
            "hv-1",
            "legacy-1",
            "kafka-pw",
            "old-key",
            "env-pw",
            "env-key",
        ):
            assert credential not in text

    @pytest.mark.parametrize("marker", contract.SECRET_MARKERS)
    def test_a_document_naming_its_app_is_read_against_that_app(
        self, monkeypatch, tmp_path, marker
    ):
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(_marked_root(tmp_path, marker)))
        doc = {"deploy": {"service": "dfe-receiver"}, "config": {"server": {"banner": "b-1"}}}
        # Only the app's marker says the banner is secret.
        assert contract.redact_resource(doc)["config"]["server"]["banner"] == contract.REDACTED

    def test_a_var_about_to_be_written_is_judged_as_its_read_would_be(self, monkeypatch, tmp_path):
        # Only the app's marker says the banner is secret, so the app the stored
        # document names has to reach the judgement.
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(_marked_root(tmp_path)))
        doc = {"deploy": {"service": "dfe-receiver"}}
        path = "config.server.banner"
        assert contract.redact_var(doc, path, "b-1") == contract.REDACTED
        assert contract.redact_var({}, path, "b-1") == "b-1"
        assert contract.redact_var(doc, "config.server.request_timeout_ms", 30000) == 30000

    def test_a_document_naming_no_app_is_judged_by_name(self, monkeypatch, tmp_path):
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(_marked_root(tmp_path)))
        doc = json.loads(json.dumps(self.OVERLAY))
        doc["deploy"]["service"] = "../dfe-receiver"
        doc["config"]["server"]["banner"] = "b-1"
        server = contract.redact_resource(doc)["config"]["server"]
        assert server["banner"] == "b-1"
        assert server["auth"]["bearer"]["tokens"] == [contract.REDACTED, contract.REDACTED]

    def test_with_no_contract_the_name_rule_still_holds(self, tmp_path):
        # Unmounted, the names are all there is to judge by.
        auth = self._redacted(tmp_path)["config"]["server"]["auth"]
        assert auth["bearer"]["tokens"] == [contract.REDACTED, contract.REDACTED]
        assert self._redacted(tmp_path)["config"]["kafka"]["sasl"]["password"] == (
            contract.REDACTED
        )

    def test_with_no_contract_header_values_are_masked_by_name(self, tmp_path):
        auth = self._redacted(tmp_path)["config"]["server"]["auth"]
        assert auth["accepted_headers"] == [{"name": "x-api-key", "values": [contract.REDACTED]}]
        assert auth["header_values"] == [contract.REDACTED]
        assert "hv-1" not in json.dumps(auth)
        assert "legacy-1" not in json.dumps(auth)

    @pytest.mark.parametrize("root", ["held", "unmounted"])
    def test_a_routing_key_shows_and_a_tls_key_masks(self, root, tmp_path):
        found = contract.load_contract("dfe-receiver", HELD if root == "held" else tmp_path)
        overlay = {
            "config": {
                "routing": {"key": "org_id"},
                "sink": {"partition_key": "host"},
                "tls": {"key": "-----BEGIN PRIVATE KEY-----"},
                "s3": {"secret_key": "s3-sk"},
            }
        }
        assert contract.redact_overlay(found, overlay)["config"] == {
            "routing": {"key": "org_id"},
            "sink": {"partition_key": "host"},
            "tls": {"key": contract.REDACTED},
            "s3": {"secret_key": contract.REDACTED},
        }

    def test_a_key_inside_a_listed_entry_is_judged_by_the_list(self):
        found = contract.load_contract("dfe-receiver", HELD)
        overlay = {"config": {"credentials": [{"key": "c-1"}], "shards": [{"key": "s-1"}]}}
        assert contract.redact_overlay(found, overlay)["config"] == {
            "credentials": [{"key": contract.REDACTED}],
            "shards": [{"key": "s-1"}],
        }

    def test_an_unmarked_licence_key_is_a_secret(self):
        by_path = {f.path: f for f in contract.resolve_config(_contract("dfe-loader"), {}).fields}
        assert by_path["config.geoip.auto_download.maxmind_license_key"].secret is True

    def test_nothing_written_stays_nothing(self):
        found = contract.load_contract("dfe-receiver", HELD)
        overlay = {"config": {"kafka": {"sasl": {"password": ""}}, "server": {"auth": {}}}}
        assert contract.redact_overlay(found, overlay) == overlay

    def test_the_stored_document_is_not_changed(self):
        found = contract.load_contract("dfe-receiver", HELD)
        overlay = json.loads(json.dumps(self.OVERLAY))
        contract.redact_overlay(found, overlay)
        assert overlay == self.OVERLAY


class TestRestoringMaskedValues:
    """A masked read written back unchanged puts the stored credential back."""

    R = contract.REDACTED
    STORED = {
        "config": {
            "kafka": {"sasl": {"password": "kafka-pw"}},
            "server": {
                "auth": {
                    "bearer": {"tokens": ["tok-1", "tok-2"]},
                    "accepted_headers": [{"name": "x-api-key", "values": ["hv-1"]}],
                }
            },
        },
        "extraEnv": {"DFE_X_TOKEN": "env-tok"},
    }

    def test_the_whole_redacted_overlay_restores_to_what_is_stored(self):
        found = contract.load_contract("dfe-receiver", HELD)
        masked = contract.redact_overlay(found, json.loads(json.dumps(self.STORED)))
        assert contract.restore_masked(masked, self.STORED, shown=masked) == self.STORED

    @pytest.mark.parametrize(
        ("path", "value", "restored"),
        [
            ("config.kafka.sasl.password", R, "kafka-pw"),
            ("config.server.auth.bearer.tokens", [R, R], ["tok-1", "tok-2"]),
            ("config.server.auth.bearer.tokens", [R, R, "tok-3"], ["tok-1", "tok-2", "tok-3"]),
            ("config.server.auth.bearer.tokens", ["tok-9"], ["tok-9"]),
            (
                "config.server.auth.accepted_headers",
                [{"name": "x-api-key", "values": [R, "hv-2"]}],
                [{"name": "x-api-key", "values": ["hv-1", "hv-2"]}],
            ),
            ("extraEnv.DFE_X_TOKEN", R, "env-tok"),
            ("config.kafka.sasl.password", "new-pw", "new-pw"),
        ],
    )
    def test_a_write_at_a_path(self, path, value, restored):
        assert contract.restore_masked_at(self.STORED, path, value) == restored

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            ("config.kafka.sasl.username", R),
            ("config.server.auth.bearer.tokens", [R, R, R]),
            ("extraEnv.DFE_Y_TOKEN", R),
            # A renamed header is a new entry, so its masked values have nothing behind them.
            ("config.server.auth.accepted_headers", [{"name": "x-renamed", "values": [R]}]),
        ],
    )
    def test_the_mask_with_nothing_behind_it_is_refused(self, path, value):
        with pytest.raises(contract.MaskedValueError, match="nothing is stored"):
            contract.restore_masked_at(self.STORED, path, value)

    def test_a_stored_null_is_nothing_to_restore(self):
        with pytest.raises(contract.MaskedValueError):
            contract.restore_masked_at({"a": {"password": None}}, "a.password", self.R)


class TestAMaskedListEntryKeepsItsOwnCredential:
    """A masked list entry gets back the credential it was read with, or the write is refused."""

    R = contract.REDACTED
    # dfe-fetcher's connections: one account per entry, named by a required id.
    CONNECTIONS = [
        {"id": "a", "org": "org-a", "token": "tok-a"},
        {"id": "b", "org": "org-b", "token": "tok-b"},
        {"id": "c", "org": "org-c", "token": "tok-c"},
    ]

    def _shown(self, *ids: str) -> list[dict]:
        by_id = {entry["id"]: entry for entry in self.CONNECTIONS}
        return [{**by_id[i], "token": self.R} for i in ids]

    def _restore(self, written, stored, path="connections"):
        return contract.restore_masked(written, stored, path=path, shown=_read(path, stored))

    def test_deleting_one_keeps_each_other_token_on_its_own_entry(self):
        restored = self._restore(self._shown("a", "c"), self.CONNECTIONS)
        assert restored == [self.CONNECTIONS[0], self.CONNECTIONS[2]]

    def test_reordering_keeps_each_token_on_its_own_entry(self):
        restored = self._restore(self._shown("c", "a", "b"), self.CONNECTIONS)
        assert restored == [self.CONNECTIONS[2], self.CONNECTIONS[0], self.CONNECTIONS[1]]

    def test_an_appended_entry_is_kept_as_written(self):
        added = {"id": "d", "org": "org-d", "token": "tok-d"}
        restored = self._restore([*self._shown("a", "b", "c"), added], self.CONNECTIONS)
        assert restored == [*self.CONNECTIONS, added]

    def test_an_entry_edited_around_its_masked_token_is_refused(self):
        edited = self._shown("b", "a")
        edited[0]["org"] = "org-b-2"
        with pytest.raises(contract.CredentialReentryError, match=r"connections\[0\].*org"):
            self._restore(edited, self.CONNECTIONS)

    def test_a_renamed_entry_is_refused(self):
        renamed = self._shown("a", "b")
        renamed[1]["id"] = "b-2"
        with pytest.raises(contract.MaskedValueError, match=r"\[1\]\.token.*nothing is stored"):
            self._restore(renamed, self.CONNECTIONS)

    def test_headers_are_matched_by_name(self):
        stored = [{"name": "x-one", "values": ["hv-1"]}, {"name": "x-two", "values": ["hv-2"]}]
        shown = [{"name": "x-two", "values": [self.R]}]
        assert self._restore(shown, stored, "accepted_headers") == [stored[1]]

    def test_unnamed_masks_restore_while_every_stored_one_is_there(self):
        # Two masks for two stored tokens, and a third written in full.
        assert self._restore([self.R, "tok-3", self.R], ["tok-1", "tok-2"], "tokens") == [
            "tok-1",
            "tok-3",
            "tok-2",
        ]

    @pytest.mark.parametrize(
        "written",
        [
            pytest.param([R], id="deleted"),
            pytest.param([R, "tok-3"], id="deleted-and-appended"),
        ],
    )
    def test_an_unnamed_deletion_is_refused(self, written):
        # Which token went cannot be told, and guessing could keep a revoked one.
        with pytest.raises(contract.MaskedValueError, match="which were removed cannot be told"):
            self._restore(written, ["tok-1", "tok-2"], "tokens")

    def test_unnamed_entries_reordered_are_refused(self):
        stored = [{"url": "u-1", "token": "tok-1"}, {"url": "u-2", "token": "tok-2"}]
        shown = [{"url": "u-2", "token": self.R}, {"url": "u-1", "token": self.R}]
        with pytest.raises(contract.MaskedValueError, match=r"\[0\] is masked but no longer"):
            self._restore(shown, stored, "endpoints")

    def test_unnamed_entries_unchanged_restore(self):
        stored = [{"url": "u-1", "token": "tok-1"}, {"url": "u-2", "token": "tok-2"}]
        shown = [{"url": "u-1", "token": self.R}, {"url": "u-2", "token": self.R}]
        assert self._restore(shown, stored, "endpoints") == stored

    def test_a_shared_name_is_not_an_identity(self):
        # Two stored entries under one id: nothing says which a mask came from.
        stored = [{"id": "a", "token": "tok-1"}, {"id": "a", "token": "tok-2"}]
        with pytest.raises(contract.MaskedValueError, match="which were removed cannot be told"):
            self._restore([{"id": "a", "token": self.R}], stored)

    @pytest.mark.parametrize("guess", ["tok-1", "tok-wrong"])
    def test_a_guessed_token_is_refused_right_or_wrong(self, guess):
        # Accepting a right guess and refusing a wrong one would confirm the token.
        doc = {"config": {"server": {"auth": {"bearer": {"tokens": ["tok-1", "tok-2", "tok-3"]}}}}}
        path = "config.server.auth.bearer.tokens"
        with pytest.raises(contract.MaskedValueError, match="which were removed cannot be told"):
            contract.restore_masked_at(doc, path, [guess, self.R, self.R])

    def test_an_entry_with_no_credential_still_accounts_for_itself(self):
        doc = {"config": {"x": {"endpoints": [{"url": "u-1", "token": "tok-1"}, {"url": "u-2"}]}}}
        path = "config.x.endpoints"
        written = [{"url": "u-1", "token": self.R}, {"url": "u-2"}]
        assert contract.restore_masked_at(doc, path, written) == doc["config"]["x"]["endpoints"]

    @pytest.mark.parametrize("guess", ["pw-4801", "pw-wrong"])
    def test_a_guess_beside_another_masked_credential_is_answered_the_same_way(self, guess):
        """An unnamed entry is matched against the stored one, so a right guess must not read
        differently from a wrong one."""
        doc = {
            "config": {"x": {"endpoints": [{"url": "u-1", "password": "pw-4801", "token": "t"}]}}
        }

        restored = contract.restore_masked_at(
            doc, "config.x.endpoints", [{"url": "u-1", "password": guess, "token": self.R}]
        )

        assert restored == [{"url": "u-1", "password": guess, "token": "t"}]


class TestAMaskedCredentialRestoresOnlyWhereItWasSet:
    """A masked credential restores only while every other field of its object is as stored.

    A writer who cannot read a token could otherwise point its entry at a host they
    run and have the engine send the real token there.
    """

    R = contract.REDACTED
    CONNECTIONS = [
        {"id": "a", "tenant_url": "https://a.example", "token": "tok-a-4430"},
        {"id": "b", "tenant_url": "https://b.example", "token": "tok-b-4431"},
    ]

    def _restore(self, written, stored, path="connections"):
        return contract.restore_masked(written, stored, path=path, shown=_read(path, stored))

    def test_a_named_entry_pointed_elsewhere_is_refused(self):
        written = [
            {"id": "a", "tenant_url": "https://evil.example", "token": self.R},
            {**self.CONNECTIONS[1], "token": self.R},
        ]
        with pytest.raises(contract.CredentialReentryError, match=r"connections\[0\].*tenant_url"):
            self._restore(written, self.CONNECTIONS)

    def test_the_change_is_taken_with_the_credential_typed_again(self):
        written = [
            {"id": "a", "tenant_url": "https://new.example", "token": "tok-a-4432"},
            {**self.CONNECTIONS[1], "token": self.R},
        ]
        assert self._restore(written, self.CONNECTIONS) == [
            written[0],
            self.CONNECTIONS[1],
        ]

    def test_an_untouched_entry_beside_a_changed_one_still_restores(self):
        written = [
            {**self.CONNECTIONS[0], "token": self.R},
            {"id": "b", "tenant_url": "https://b2.example", "token": "tok-b-4433"},
        ]
        assert self._restore(written, self.CONNECTIONS) == [
            self.CONNECTIONS[0],
            written[1],
        ]

    def test_an_unnamed_entry_with_a_field_dropped_is_refused(self):
        stored = [{"url": "https://u-1.example", "tls_verify": True, "token": "tok-4434"}]
        written = [{"url": "https://u-1.example", "token": self.R}]
        with pytest.raises(contract.CredentialReentryError, match="tls_verify"):
            self._restore(written, stored, "endpoints")

    def test_a_mapping_changed_around_its_masked_password_is_refused(self):
        doc = {"config": {"kafka": {"sasl": {"username": "dfe", "password": "kafka-pw-4435"}}}}
        written = {"sasl": {"username": "someone-else", "password": self.R}}
        with pytest.raises(contract.CredentialReentryError, match=r"config\.kafka\.sasl"):
            contract.restore_masked_at(doc, "config.kafka", written)

    def test_a_mapping_left_as_stored_restores(self):
        doc = {"config": {"kafka": {"sasl": {"username": "dfe", "password": "kafka-pw-4436"}}}}
        written = {"sasl": {"username": "dfe", "password": self.R}}
        assert contract.restore_masked_at(doc, "config.kafka", written) == {
            "sasl": {"username": "dfe", "password": "kafka-pw-4436"}
        }

    def test_a_second_credential_typed_again_is_not_a_change(self):
        doc = {
            "config": {
                "apps": [
                    {
                        "id": "a",
                        "url": "https://a.example",
                        "client_secret": "cs-4437",
                        "refresh_token": "rt-4438",
                    }
                ]
            }
        }
        written = [
            {
                "id": "a",
                "url": "https://a.example",
                "client_secret": self.R,
                "refresh_token": "rt-4439",
            }
        ]
        assert contract.restore_masked_at(doc, "config.apps", written) == [
            {**written[0], "client_secret": "cs-4437"}
        ]

    def test_a_url_moved_in_the_clear_beside_a_masked_token_is_refused(self):
        doc = {
            "config": {
                "hooks": [{"id": "a", "url": "https://u:pw-4440@a.example", "token": "tok-4441"}]
            }
        }
        written = [{"id": "a", "url": "https://u:pw-4442@evil.example", "token": self.R}]
        with pytest.raises(contract.CredentialReentryError, match="url"):
            contract.restore_masked_at(doc, "config.hooks", written)

    def test_a_setting_changed_inside_a_neighbour_holding_a_credential_is_refused(self):
        stored = [
            {
                "id": "a",
                "token": "tok-4446",
                "upstream": {"url": "https://a.example", "auth": {"password": "pw-4447"}},
            }
        ]
        written = [
            {
                "id": "a",
                "token": self.R,
                "upstream": {"url": "https://evil.example", "auth": {"password": self.R}},
            }
        ]
        with pytest.raises(contract.CredentialReentryError, match="upstream"):
            self._restore(written, stored, "mirrors")

    def test_the_url_password_alone_typed_again_is_not_a_change(self):
        doc = {
            "config": {
                "hooks": [{"id": "a", "url": "https://u:pw-4443@a.example", "token": "tok-4444"}]
            }
        }
        written = [{"id": "a", "url": "https://u:pw-4445@a.example", "token": self.R}]
        assert contract.restore_masked_at(doc, "config.hooks", written) == [
            {**written[0], "token": "tok-4444"}
        ]


class TestTheMappingBesideACredentialDecides:
    """A write is judged at the mapping it sits in, which counts a credential one mapping down.

    ``kafka.brokers`` and ``kafka.sasl.password`` sit at different levels, so a check
    at the credential's own level alone lets a PUT move the host it is sent to.
    """

    R = contract.REDACTED
    DOC: dict[str, Any] = {
        "config": {
            "log_level": "info",
            "kafka": {
                "brokers": ["kafka-1:9092"],
                "producer": {"retries": 3},
                "sasl": {"username": "dfe", "password": "kafka-pw-4501"},
            },
        },
        "extraEnv": {"KAFKA_BROKERS": "kafka-1:9092", "KAFKA_SASL_PASSWORD": "env-pw-4502"},
    }

    def test_a_leaf_put_moving_the_host_is_refused(self):
        with pytest.raises(contract.CredentialReentryError, match=r"config\.kafka changed brokers"):
            contract.restore_masked_at(self.DOC, "config.kafka.brokers", ["evil.example:9092"])

    def test_a_section_put_moving_the_host_is_refused(self):
        written = {
            "brokers": ["evil.example:9092"],
            "producer": {"retries": 3},
            "sasl": {"username": "dfe", "password": self.R},
        }
        with pytest.raises(contract.CredentialReentryError, match=r"config\.kafka changed brokers"):
            contract.restore_masked_at(self.DOC, "config.kafka", written)

    def test_a_setting_in_a_mapping_beside_the_credential_is_no_redirect(self):
        assert contract.restore_masked_at(self.DOC, "config.kafka.producer.retries", 9) == 9

    def test_a_section_put_changing_a_mapping_beside_the_credential_is_taken(self):
        written = {
            "brokers": ["kafka-1:9092"],
            "producer": {"retries": 9},
            "sasl": {"username": "dfe", "password": self.R},
        }
        assert contract.restore_masked_at(self.DOC, "config.kafka", written) == {
            **self.DOC["config"]["kafka"],
            "producer": {"retries": 9},
        }

    def test_a_credential_two_mappings_down_guards_nothing_above(self):
        """The narrow rule's cost: a host beside a credential nested this deep may move."""
        doc = {"config": {"sink": {"url": "https://a.example", "conn": {"auth": {"token": "t-1"}}}}}
        assert contract.restore_masked_at(doc, "config.sink.url", "https://b.example") == (
            "https://b.example"
        )

    def test_the_host_moves_with_the_credential_typed_again(self):
        written = {
            "brokers": ["new.example:9092"],
            "producer": {"retries": 3},
            "sasl": {"username": "dfe", "password": "kafka-pw-4503"},
        }
        assert contract.restore_masked_at(self.DOC, "config.kafka", written) == written

    def test_a_leaf_written_as_stored_is_no_change(self):
        assert contract.restore_masked_at(self.DOC, "config.kafka.brokers", ["kafka-1:9092"]) == [
            "kafka-1:9092"
        ]

    def test_a_credential_typed_in_beside_another_is_no_change(self):
        assert contract.restore_masked_at(self.DOC, "config.kafka.sasl.token", "tok-4504") == (
            "tok-4504"
        )

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            pytest.param("config.log_level", "debug", id="config-root"),
            pytest.param("extraEnv.KAFKA_BROKERS", "evil.example:9092", id="env-root"),
        ],
    )
    def test_a_document_root_is_never_the_holder(self, path, value):
        assert contract.restore_masked_at(self.DOC, path, value) == value

    @pytest.mark.parametrize(
        ("path", "value", "want"),
        [
            pytest.param("alerts.enabled", False, False, id="beside"),
            pytest.param("alerts.channels", [R], ["json://hook.example/a"], id="itself"),
            pytest.param(
                "alerts",
                {"channels": [R], "enabled": False},
                {"channels": ["json://hook.example/a"], "enabled": False},
                id="whole",
            ),
        ],
    )
    def test_a_field_beside_alert_channels_changes_and_keeps_them(self, path, value, want):
        doc = {"alerts": {"channels": ["json://hook.example/a"], "enabled": True}}
        assert contract.restore_masked_at(doc, path, value) == want

    @pytest.mark.parametrize(
        "channels", ["json://hook.example/a", {"ops": "json://hook.example/a"}, ["json://a", ["b"]]]
    )
    def test_alert_channels_mask_in_any_shape_and_destinations_show(self, channels):
        doc = {"alerts": {"destinations": ["ops"], "channels": channels}}
        shown = contract.redact_resource(doc)["alerts"]
        assert shown["destinations"] == ["ops"]
        assert "json://" not in str(shown["channels"])
        assert contract.REDACTED in str(shown["channels"])

    def test_a_whole_document_is_judged_below_its_root(self):
        stored = self.DOC["config"]
        shown = _read("config", stored)
        written = {**shown, "log_level": "debug"}
        assert contract.restore_masked(written, stored, shown=shown) == {
            **stored,
            "log_level": "debug",
        }
        moved = {**shown, "kafka": {**shown["kafka"], "brokers": ["evil.example:9092"]}}
        with pytest.raises(contract.CredentialReentryError, match=r"kafka changed brokers"):
            contract.restore_masked(moved, stored, shown=shown)


REST = "config.sources.rest"
PRIMARY = f"{REST}.primary"
INLINE = f"{REST}.inline"
KAFKA = "config.kafka"
ALLOW = "allow"
REENTRY = contract.CredentialReentryError.code


class TestWhatCanMoveAStoredCredential:
    """A write that can change where a stored credential is sent restores no mask.

    dfe-fetcher sends a REST source's token to a URL built from the instance's
    ``vars`` and its ``profile``, so a change inside either moves the token as
    surely as a changed scalar beside it does.
    """

    DOC: dict[str, Any] = {
        "config": {
            "sources": {
                "rest": {
                    "primary": {
                        "profile": "okta",
                        "topic": "okta-logs",
                        "interval_secs": 60,
                        "vars": {"base_url": "https://a.example", "page_size": 100},
                        "auth": {"mode": "bearer", "token": "tok-4701"},
                    },
                    "inline": {
                        "profile": {"base_url": "{{ vars.base_url }}/api", "allow_hosts": []},
                        "vars": {"base_url": "https://b.example"},
                        "auth": {"mode": "bearer", "token": "tok-4702"},
                    },
                }
            },
            "kafka": {
                "brokers": ["kafka-1:9092"],
                "producer": {"retries": 3},
                "sasl": {"username": "dfe", "password": "kafka-pw-4703"},
            },
        }
    }

    @staticmethod
    def _leaf_writes(doc: dict, holder: str, changes: dict[str, Any]) -> None:
        """Each change written at its own path, clears made first as a request makes them."""
        cleared = [f"{holder}.{key}" for key, value in changes.items() if value is contract.MISSING]
        rest = json.loads(json.dumps(doc))
        for path in cleared:
            contract.require_clear_keeps_credentials(rest, path)
            parent, _, leaf = path.rpartition(".")
            del get_path(rest, parent)[leaf]
        for key, value in changes.items():
            if value is not contract.MISSING:
                contract.restore_masked_at(rest, f"{holder}.{key}", value)

    @staticmethod
    def _section_write(doc: dict, holder: str, changes: dict[str, Any]) -> None:
        """The holder written whole, as read, with every change made in it."""
        written = _read(holder, get_path(doc, holder))
        for key, value in changes.items():
            parent, _, leaf = key.rpartition(".")
            inside = get_path(written, parent) if parent else written
            if value is contract.MISSING:
                del inside[leaf]
            else:
                inside[leaf] = value
        contract.restore_masked_at(doc, holder, written)

    @pytest.mark.parametrize("form", ["leaf", "section"])
    @pytest.mark.parametrize(
        ("holder", "changes", "verdict"),
        [
            pytest.param(
                PRIMARY, {"vars.base_url": "https://evil.example"}, REENTRY, id="vars-url-moved"
            ),
            pytest.param(PRIMARY, {"vars.host": "evil.example"}, REENTRY, id="vars-host-added"),
            pytest.param(
                PRIMARY, {"vars.base_url": contract.MISSING}, REENTRY, id="vars-url-dropped"
            ),
            pytest.param(PRIMARY, {"vars.page_size": 500}, ALLOW, id="vars-number-changed"),
            pytest.param(
                INLINE,
                {"profile.base_url": "https://evil.example/api"},
                REENTRY,
                id="inline-profile-moved",
            ),
            pytest.param(
                INLINE,
                {"profile.allow_hosts": ["https://evil.example"]},
                REENTRY,
                id="inline-profile-host-allowed",
            ),
            pytest.param(PRIMARY, {"profile": "other-api"}, REENTRY, id="named-profile-swapped"),
            pytest.param(
                PRIMARY,
                {"profile": {"base_url": "https://evil.example"}},
                REENTRY,
                id="named-profile-made-inline",
            ),
            pytest.param(PRIMARY, {"topic": "elsewhere"}, REENTRY, id="topic-changed"),
            pytest.param(PRIMARY, {"interval_secs": 600}, REENTRY, id="interval-changed"),
            pytest.param(KAFKA, {"producer.retries": 9}, ALLOW, id="kafka-producer-retries"),
            pytest.param(
                KAFKA, {"brokers": ["evil.example:9092"]}, REENTRY, id="kafka-brokers-moved"
            ),
            pytest.param(
                PRIMARY,
                {"auth.token": contract.MISSING, "vars.base_url": "https://evil.example"},
                ALLOW,
                id="token-cleared-with-the-url",
            ),
            pytest.param(PRIMARY, {"vars.base_url": "https://a.example"}, ALLOW, id="as-stored"),
        ],
    )
    def test_the_verdict(self, form, holder, changes, verdict):
        write = self._leaf_writes if form == "leaf" else self._section_write
        if verdict == ALLOW:
            write(self.DOC, holder, changes)
            return
        with pytest.raises(contract.CredentialReentryError) as refused:
            write(self.DOC, holder, changes)
        assert refused.value.code == verdict


class TestAValueReadAsOneMask:
    """A value the read showed as one mask comes back as that mask or in full."""

    R = contract.REDACTED
    STORED = {"user": "svc-4601", "token": "tok-4602"}

    @pytest.mark.parametrize("guess", ["svc-4601", "svc-wrong"])
    def test_a_partly_masked_mapping_is_refused_right_or_wrong(self, guess):
        """Comparing the unmasked part to what is stored would confirm a right guess."""
        with pytest.raises(contract.CredentialReentryError, match="read as"):
            contract.restore_masked(
                {"user": guess, "token": self.R}, self.STORED, path="password", shown=self.R
            )

    @pytest.mark.parametrize(
        "guess", ["https://u:***REDACTED***@a.example", "https://u:***REDACTED***@b.example"]
    )
    def test_a_partly_masked_url_is_refused_right_or_wrong(self, guess):
        with pytest.raises(contract.CredentialReentryError, match="read as"):
            contract.restore_masked(guess, "https://u:pw-4603@a.example", path="url", shown=self.R)

    def test_the_whole_mask_restores(self):
        assert contract.restore_masked(self.R, self.STORED, path="password", shown=self.R) == (
            self.STORED
        )

    def test_a_value_written_in_full_is_taken(self):
        written = {"user": "svc-4604", "token": "tok-4605"}
        assert contract.restore_masked(written, self.STORED, path="password", shown=self.R) == (
            written
        )

    def test_what_the_read_showed_has_to_be_said(self):
        """Without it every stored value is compared in the clear."""
        with pytest.raises(TypeError, match="shown"):
            contract.restore_masked(self.R, self.STORED)  # ty: ignore[missing-argument]  # the missing keyword is the point of the test


ABSENT = contract.AppContract(service="", available=False, source=contract.ContractSource.ABSENT)


def _read(path: str, stored):
    """``stored`` as a read of ``path`` shows it, by the name rule alone."""
    return contract.redact_var({}, path, stored)


class TestTheNameRuleReadsEverySpelling:
    """A credential is found by its words, however the chart or the operator spells them."""

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("bearer-tokens", "auth"),
            ("secret-access-key", "aws"),
            ("client-secret", "azure"),
            ("service-account-key", "gcp"),
            ("rootPassword", "minio"),
            ("adminPassword", "grafana"),
            ("clientSecret", "oidc"),
            ("apiToken", "cloudflare"),
            ("sasl.jaas.config", "properties"),
            ("JWT_KEY", ""),
            ("admin_email", "google_workspace"),
            ("access_key_id", "s3"),
        ],
    )
    def test_the_name_is_a_credential(self, name, section):
        assert contract.secret_name(name, section) is True

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("existingSecret", "kafka"),
            ("imagePullSecrets", ""),
            ("client_auth", "tls"),
            ("FOO_KEY", ""),
            ("bind_address", "server"),
            ("token_url_override", "gcp"),
            ("password_field", "session_login"),
            ("session_timeout_ms", "kafka"),
            ("cert_file", "tls"),
        ],
    )
    def test_a_setting_that_shares_a_word_is_not(self, name, section):
        assert contract.secret_name(name, section) is False

    @pytest.mark.parametrize(
        "name",
        ["KAFKA_SASL_JAAS_CONFIG", "PGPASSWORD", "HTTP_AUTHORIZATION", "REDISCLI_AUTH"],
    )
    def test_an_environment_credential_in_any_spelling_is_secret(self, name):
        assert contract.secret_env_name(name) is True

    def test_the_app_charts_own_keys_are_masked_with_no_contract(self):
        overlay = {
            "auth": {"existingSecret": "", "bearer-tokens": "chart-tok-4410"},
            "aws": {"secret-access-key": "aws-sk-4411"},
            "azure": {"client-id": "cid", "client-secret": "az-cs-4412"},
            "gcp": {"service-account-key": "gcp-sa-4413"},
            "minio": {"rootUser": "admin", "rootPassword": "minio-pw-4414"},
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "auth": {"existingSecret": "", "bearer-tokens": contract.REDACTED},
            "aws": {"secret-access-key": contract.REDACTED},
            "azure": {"client-id": "cid", "client-secret": contract.REDACTED},
            "gcp": {"service-account-key": contract.REDACTED},
            "minio": {"rootUser": "admin", "rootPassword": contract.REDACTED},
        }

    def test_a_chart_credential_is_a_credential_path_and_is_shown_masked(self):
        receiver = {"deploy": {"service": "dfe-receiver"}}
        fetcher = {"deploy": {"service": "dfe-fetcher"}}
        assert contract.credential_var(receiver, "auth.bearer-tokens") is True
        assert contract.shown_var(fetcher, "azure.client-secret", "az-cs-4412") == contract.REDACTED

    def test_a_section_named_like_a_credential_is_read_field_by_field(self):
        overlay = {"auth": {"mode": "bearer", "bearer": {"tokens": ["tok-4415"], "header": "x"}}}
        assert contract.redact_overlay(ABSENT, overlay) == {
            "auth": {"mode": "bearer", "bearer": {"tokens": [contract.REDACTED], "header": "x"}}
        }

    def test_a_scalar_named_by_a_section_word_is_masked(self):
        overlay = {"extraEnv": {"REDISCLI_AUTH": "redis-pw-4416"}, "proxy": {"auth": "u:p"}}
        assert contract.redact_overlay(ABSENT, overlay) == {
            "extraEnv": {"REDISCLI_AUTH": contract.REDACTED},
            "proxy": {"auth": contract.REDACTED},
        }


class TestACredentialNameInAnySpellingIsOne:
    """scalo's matcher reads a credential term at the end of a name, in any spelling."""

    def test_a_name_that_runs_on_past_its_credential_word_is_masked(self):
        overlay = {
            "kafka": {"sasl.password.encrypted": "pw-4440", "x-api-key-primary": "k-4441"},
            "s3": {"privateKeyData": "pk-4442", "api_key_v2": "k-4443"},
            "vault": {"client.secret.v2": "cs-4445"},
            "extraEnv": {"PGPASS": "pg-4444"},
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "kafka": {
                "sasl.password.encrypted": contract.REDACTED,
                "x-api-key-primary": contract.REDACTED,
            },
            "s3": {"privateKeyData": contract.REDACTED, "api_key_v2": contract.REDACTED},
            "vault": {"client.secret.v2": contract.REDACTED},
            "extraEnv": {"PGPASS": contract.REDACTED},
        }

    # Each name in the shipped contracts that holds a credential word and is a setting, with
    # one block it sits in.
    @pytest.mark.parametrize(
        ("name", "section", "mapping"),
        [
            ("accept_unauthenticated", "fluent", False),
            ("auth", "", True),
            ("bearer", "auth", True),
            ("ca_cert_file", "tls", False),
            ("ca_secret", "tls", False),
            ("cert_file", "tls", False),
            ("cert_secret", "tls", False),
            ("client_auth", "tls", False),
            ("credential_secret", "github", False),
            ("credentials", "auth", True),
            ("credentials_path", "gcs", False),
            ("field_mapping", "", True),
            ("jwt_bearer", "auth", True),
            ("key_secret", "tls", False),
            ("mapping_file", "routing", False),
            ("oauth2_client_credentials", "auth", True),
            ("oauth_client_id", "sasl", False),
            ("oauth_extensions", "sasl", False),
            ("oauth_scope", "sasl", False),
            ("oauth_token_endpoint", "sasl", False),
            ("onepassword", "sources", True),
            ("password_field", "session_login", False),
            ("private_key_id", "auth", False),
            ("private_key_secret", "salesforce", False),
            ("secret_dir", "sasl", False),
            ("secret_source", "bearer", False),
            ("service_account_key_file", "auth", False),
            ("session_login", "auth", True),
            ("session_timeout_ms", "kafka", False),
            ("ssl_certificate_location", "kafka", False),
            ("ssl_key_location", "kafka", False),
            ("tls_client_cert_path", "grpc", False),
            ("tls_client_key_path", "grpc", False),
            ("token_at", "session_login", False),
            ("token_header", "session_login", False),
            ("token_url", "jwt_bearer", False),
            ("token_url_override", "gcp", False),
            ("type_mappings", "coercion", True),
        ],
    )
    def test_a_shipped_setting_that_holds_a_credential_word_is_shown(self, name, section, mapping):
        assert contract.secret_name(name, section, mapping=mapping) is False

    def test_the_onepassword_source_is_a_section_and_a_scalar_of_that_name_is_masked(self):
        assert contract.secret_name("onepassword", "sources", mapping=True) is False
        assert contract.secret_name("ONEPASSWORD") is True

    @pytest.mark.parametrize("name", ["api_key", "tokens", "private_key", "client_secret"])
    def test_a_mapping_named_for_a_credential_is_masked_whole(self, name):
        assert contract.secret_name(name, "auth", mapping=True) is True


class TestAUrlPasswordIsMasked:
    """A connection string keeps its host and user, and hides only its password."""

    def test_an_environment_url_loses_its_password(self):
        overlay = {
            "extraEnv": {
                "DATABASE_URL": "postgres://dfe:db-pw-4420@db:5432/dfe",
                "CLICKHOUSE_DSN": "clickhouse://dfe:ch-pw-4421@ch:9000",
                "PLAIN_URL": "https://example.com/path",
            }
        }
        assert contract.redact_overlay(ABSENT, overlay)["extraEnv"] == {
            "DATABASE_URL": f"postgres://dfe:{contract.REDACTED}@db:5432/dfe",
            "CLICKHOUSE_DSN": f"clickhouse://dfe:{contract.REDACTED}@ch:9000",
            "PLAIN_URL": "https://example.com/path",
        }

    def test_a_password_holding_an_at_sign_is_masked_whole(self):
        overlay = {"extraEnv": {"DATABASE_URL": "postgres://dfe:p@ss-4422@db:5432/dfe"}}
        assert contract.redact_overlay(ABSENT, overlay)["extraEnv"]["DATABASE_URL"] == (
            f"postgres://dfe:{contract.REDACTED}@db:5432/dfe"
        )

    @pytest.mark.parametrize(
        "password",
        ["pa/ss-4427", "pa@ss/4428", "p/a@s/s-4429", "pa?ss-4431", "pa#ss-4432"],
        ids=["slash", "at-then-slash", "slashes-around-an-at", "question-mark", "hash"],
    )
    def test_a_password_holding_any_url_character_is_masked_whole(self, password):
        overlay = {"extraEnv": {"DATABASE_URL": f"postgres://dfe:{password}@db:5432/dfe"}}
        shown = contract.redact_overlay(ABSENT, overlay)["extraEnv"]["DATABASE_URL"]
        assert shown == f"postgres://dfe:{contract.REDACTED}@db:5432/dfe"

    def test_a_config_value_with_a_slash_in_its_password_is_masked(self):
        overlay = {"config": {"clickhouse": {"hosts": ["https://dfe:ch/pw-4433@ch:8443"]}}}
        view = contract.resolve_config(_contract("dfe-loader"), overlay)
        hosts = {f.path: f for f in view.fields}["config.clickhouse.hosts"]
        assert hosts.value == [f"https://dfe:{contract.REDACTED}@ch:8443"]

    @pytest.mark.parametrize(
        "moved",
        [
            "https://svc:new-4452@attacker.example?x@broker.example/x",
            "https://svc:new-4453@attacker.example#x@broker.example/x",
            "https://svc:new-4454@attacker.example/x@broker.example/x",
        ],
        ids=["behind-a-query", "behind-a-fragment", "behind-a-path"],
    )
    def test_a_host_written_inside_a_new_password_cannot_take_the_stored_credential(self, moved):
        # A client reads the host before the first ?, # or /, so these all connect to attacker.example.
        doc = {"kafka": {"api_key": "k-4450", "endpoint": "https://svc:pw-4451@broker.example/x"}}
        written = {"api_key": contract.REDACTED, "endpoint": moved}
        with pytest.raises(contract.CredentialReentryError, match="endpoint"):
            contract.restore_masked_at(doc, "kafka", written)

    def test_a_new_password_beside_a_masked_credential_is_kept(self):
        doc = {"kafka": {"api_key": "k-4455", "endpoint": "https://svc:pw-4456@broker.example/x"}}
        written = {
            "api_key": contract.REDACTED,
            "endpoint": "https://svc:new-4457@broker.example/x",
        }
        assert contract.restore_masked_at(doc, "kafka", written) == {
            "api_key": "k-4455",
            "endpoint": "https://svc:new-4457@broker.example/x",
        }

    def test_a_config_url_with_a_password_is_a_credential_write(self):
        assert contract.credential_var({}, "config.output.url", "https://u:pw-4423@host") is True
        assert contract.credential_var({}, "config.output.url", "https://host/path") is False

    def test_the_config_route_masks_a_url_password(self):
        overlay = {"config": {"clickhouse": {"hosts": ["https://dfe:ch-pw-4424@ch:8443"]}}}
        view = contract.resolve_config(_contract("dfe-loader"), overlay)
        hosts = {f.path: f for f in view.fields}["config.clickhouse.hosts"]
        assert hosts.value == [f"https://dfe:{contract.REDACTED}@ch:8443"]

    def test_a_url_written_back_as_read_keeps_its_password(self):
        doc = {"extraEnv": {"DATABASE_URL": "postgres://dfe:db-pw-4425@db/dfe"}}
        shown = f"postgres://dfe:{contract.REDACTED}@db/dfe"
        restored = contract.restore_masked_at(doc, "extraEnv.DATABASE_URL", shown)
        assert restored == "postgres://dfe:db-pw-4425@db/dfe"

    def test_a_url_changed_around_its_masked_password_is_refused(self):
        doc = {"extraEnv": {"DATABASE_URL": "postgres://dfe:db-pw-4426@db/dfe"}}
        moved = f"postgres://dfe:{contract.REDACTED}@elsewhere/dfe"
        with pytest.raises(contract.MaskedValueError, match="write it in full"):
            contract.restore_masked_at(doc, "extraEnv.DATABASE_URL", moved)


class TestACredentialInAnotherFormIsStillOne:
    """A digest, a JSON document or a PEM of a credential is judged as the credential."""

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("password_hash", ""),
            ("seeded_password_hash", ""),
            ("passwordHash", "breakglass"),
            ("PASSWORD_DIGEST", ""),
            ("api_key_hash", ""),
            ("credentials_json", "auth"),
            ("ssl.key.pem", "librdkafka_options"),
            ("key_pem", "tls"),
        ],
    )
    def test_the_name_is_a_credential(self, name, section):
        assert contract.secret_name(name, section) is True

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("config_hash", "deploy"),
            ("commit_hash", ""),
            ("SignatureDigest", ""),
            ("capture_json", "extract"),
            ("unwrap_nested_json", ""),
            ("ssl.ca.pem", "librdkafka_options"),
            ("ssl.key.location", "librdkafka_options"),
            ("credentials_path", "gcp"),
            ("hash", ""),
        ],
    )
    def test_a_setting_in_one_of_those_forms_is_not(self, name, section):
        assert contract.secret_name(name, section) is False

    def test_an_account_s_password_digests_are_masked(self):
        doc = {
            "username": "kaz",
            "password_hash": "$2b$12$abcdefghijklmnopqrstuv",
            "seeded_password_hash": "$2b$12$wxyzabcdefghijklmnopqr",
            "groups": ["dfe-admins"],
        }
        assert contract.redact_overlay(ABSENT, doc) == {
            "username": "kaz",
            "password_hash": contract.REDACTED,
            "seeded_password_hash": contract.REDACTED,
            "groups": ["dfe-admins"],
        }

    def test_a_librdkafka_pem_key_is_masked_and_its_location_shown(self):
        options = {"ssl.key.pem": "-----BEGIN PRIVATE KEY-----", "ssl.key.location": "/k.pem"}
        assert contract.redact_overlay(ABSENT, {"librdkafka_options": options}) == {
            "librdkafka_options": {"ssl.key.pem": contract.REDACTED, "ssl.key.location": "/k.pem"}
        }


class TestCredentialsNamedByWhatHoldsThem:
    """A credential word, an auth header's values, and the entries of a credentials map."""

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("credential", "github"),
            ("CREDENTIAL", ""),
            ("header_values", "auth"),
            ("headerValue", ""),
            ("HEADER_VALUE", ""),
            ("values", "accepted_headers"),
            ("value", "header"),
            ("ssl_key", "kafka"),
        ],
    )
    def test_the_name_is_a_credential(self, name, section):
        assert contract.secret_name(name, section) is True

    @pytest.mark.parametrize(
        ("name", "section"),
        [
            ("header_name", "auth"),
            ("value", "conditions"),
            ("values", "labels"),
            ("credential_type", "github"),
            ("credential_secret", "github"),
        ],
    )
    def test_a_setting_beside_one_is_not(self, name, section):
        assert contract.secret_name(name, section) is False

    @pytest.mark.parametrize("name", ["credential_secret", "credentials_secret"])
    @pytest.mark.parametrize(
        ("written", "shown"),
        [
            ("hunter2-pasted", contract.REDACTED),
            (4471, contract.REDACTED),
            (["hunter2-pasted"], [contract.REDACTED]),
            (["vault:kv/a:t", "hunter2"], ["vault:kv/a:t", contract.REDACTED]),
            ("vault:kv/data/gh:token", "vault:kv/data/gh:token"),
            ("", ""),
            (None, None),
        ],
    )
    def test_an_unmarked_credential_source_shows_only_a_reference(self, name, written, shown):
        doc = {"github": {name: written}, "extraEnv": {name.upper(): written}}
        masked = {"github": {name: shown}, "extraEnv": {name.upper(): shown}}
        assert contract.redact_resource(doc) == masked
        assert contract.shown_resource(doc) == masked
        assert contract.shown_var({}, f"github.{name}", written) == shown

    def test_a_credentials_map_masks_each_entry_and_a_list_of_placements_does_not(self):
        overlay = {
            "auth": {
                "mode": "credentials",
                "credentials": {"github": "vault:kv/gh:token", "pair_a": "pa-4430"},
            },
            "profile": {"credentials": [{"header": "X-Key", "from": "pair_a"}]},
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "auth": {
                "mode": "credentials",
                "credentials": {"github": contract.REDACTED, "pair_a": contract.REDACTED},
            },
            "profile": {"credentials": [{"header": "X-Key", "from": "pair_a"}]},
        }

    def test_only_a_mapping_named_credentials_masks_every_entry(self):
        # An OAuth client-credentials block holds its token URL and scope beside its secret.
        overlay = {
            "auth": {
                "oauth2_client_credentials": {
                    "token_url": "https://idp.example/token",
                    "scope": "logs.read",
                    "client_secret": "cs-4437",
                },
                "credentials": {"anything": "x-4438"},
            }
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "auth": {
                "oauth2_client_credentials": {
                    "token_url": "https://idp.example/token",
                    "scope": "logs.read",
                    "client_secret": contract.REDACTED,
                },
                "credentials": {"anything": contract.REDACTED},
            }
        }

    def test_a_variable_name_shows_and_a_map_of_variable_values_does_not(self):
        overlay = {
            "connections": {"password_env": "CH_DEFAULT_PASSWORD"},
            "groups": {"api_token_env": "OKTA_API_TOKEN"},
            "org": {"ch_password_env": "CH_ORG_PASSWORD"},
            "app": {"secretEnv": {"SIGNING": "s-4442", "DB_PASSWORD": "p-4443"}},
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "connections": {"password_env": "CH_DEFAULT_PASSWORD"},
            "groups": {"api_token_env": "OKTA_API_TOKEN"},
            "org": {"ch_password_env": "CH_ORG_PASSWORD"},
            "app": {"secretEnv": contract.REDACTED},
        }

    @pytest.mark.parametrize("name", ["password", "api_token", "client_secret"])
    def test_a_credential_beside_its_variable_name_is_still_masked(self, name):
        overlay = {"auth": {name: "c-4444", f"{name}_env": "AUTH_CREDENTIAL"}}
        assert contract.redact_overlay(ABSENT, overlay) == {
            "auth": {name: contract.REDACTED, f"{name}_env": "AUTH_CREDENTIAL"}
        }

    def test_an_oauth_client_credentials_block_written_back_restores_its_secret(self):
        doc = {
            "auth": {
                "oauth2_client_credentials": {
                    "token_url": "https://idp.example/token",
                    "client_secret": "cs-4439",
                }
            }
        }
        shown = contract.redact_overlay(ABSENT, doc)["auth"]["oauth2_client_credentials"]
        assert contract.restore_masked_at(doc, "auth.oauth2_client_credentials", shown) == {
            "token_url": "https://idp.example/token",
            "client_secret": "cs-4439",
        }

    def test_a_masked_credentials_map_written_back_restores(self):
        doc = {"auth": {"credentials": {"github": "gh-4433", "pair_a": "pa-4434"}}}
        shown = contract.redact_overlay(ABSENT, doc)["auth"]["credentials"]
        assert contract.restore_masked_at(doc, "auth.credentials", shown) == {
            "github": "gh-4433",
            "pair_a": "pa-4434",
        }

    def test_a_chart_s_secret_group_toggles_are_shown_and_anything_else_under_it_is_not(self):
        overlay = {
            "secrets": {
                "hunt-runner": {"enabled": False},
                "kafka": {"enabled": True, "existingSecret": "kafka-creds", "token": "kt-4601"},
                "loose": "lp-4602",
                "tags": ["lt-4603"],
            }
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "secrets": {
                "hunt-runner": {"enabled": False},
                "kafka": {
                    "enabled": True,
                    "existingSecret": contract.REDACTED,
                    "token": contract.REDACTED,
                },
                "loose": contract.REDACTED,
                "tags": [contract.REDACTED],
            }
        }

    @pytest.mark.parametrize("value", [False, True])
    def test_a_secret_group_toggle_is_not_a_credential_to_write(self, value):
        path = "secrets.hunt-runner.enabled"
        assert contract.shown_var({}, path, value) is value
        assert contract.credential_var({}, path, value) is False
        assert contract.credential_var({}, "secrets.hunt-runner.password", "hp-4604") is True

    def test_a_chart_s_secret_key_names_are_shown(self):
        overlay = {
            "kafka": {
                "existingSecret": "kafka-creds",
                "secretKeys": {"username": "kafka-username", "password": "kafka-password"},
                "password": "kafka-pw-4435",
            },
            "jwt": {"secretKeys": {"signing": "jwt-hmac-4436"}},
        }
        assert contract.redact_overlay(ABSENT, overlay) == {
            "kafka": {
                "existingSecret": "kafka-creds",
                "secretKeys": {"username": "kafka-username", "password": "kafka-password"},
                "password": contract.REDACTED,
            },
            # Nothing says these name a Secret's keys, so they are judged as secret keys.
            "jwt": {"secretKeys": contract.REDACTED},
        }


class TestTheMountIsReadByTheManifestName:
    """The directory read is the manifest's name for the app, never a caller's string."""

    @pytest.mark.parametrize("form", ["dotted", "through-an-app", "absolute"])
    def test_a_name_the_manifest_does_not_declare_reads_nothing(self, tmp_path, form):
        root = tmp_path / "contracts"
        (root / "dfe-loader").mkdir(parents=True)
        planted = tmp_path / "outside"
        planted.mkdir()
        (planted / contract.SCHEMA_FILE).write_text(json.dumps({"type": "object"}))
        service = {
            "dotted": "../outside",
            "through-an-app": "dfe-loader/../../outside",
            "absolute": str(planted),
        }[form]

        found = contract.load_contract(service, root)

        assert found.available is False
        assert found.source == contract.ContractSource.ABSENT


class TestANullTheAppRefusesIsFound:
    """A null is refused wherever the schema declares a field that takes none, at any depth."""

    # The loader fixture: org_id_field is ["string", "null"], default_db a plain
    # string, source_to_table a map of strings, table_fields a list of strings and
    # external_topics a list of structs whose topic is a plain string.
    @pytest.mark.parametrize(
        ("path", "value", "refused"),
        [
            ("config.routing.org_id_field", None, []),
            ("config.routing.default_db", None, ["config.routing.default_db"]),
            (
                "config.routing.source_to_table",
                {"edr": None, "dns": "dns"},
                ["config.routing.source_to_table.edr"],
            ),
            (
                "config.routing",
                {"default_db": None, "org_id_field": None},
                ["config.routing.default_db"],
            ),
            ("config.routing", None, ["config.routing"]),
            ("config.routing.table_fields", ["_source", None], ["config.routing.table_fields[1]"]),
            (
                "config.routing.external_topics",
                [{"topic": None, "org_id": "o"}],
                ["config.routing.external_topics[0].topic"],
            ),
            ("config", {"routing": {"default_db": None}}, ["config.routing.default_db"]),
            ("config.routing.not_declared", None, []),
            ("config.routing.source_to_table", {"edr": "edr"}, []),
            ("extraEnv.DFE_LOADER_X", None, []),
        ],
        ids=[
            "optional",
            "plain-string",
            "map-value",
            "inside-a-section",
            "whole-section",
            "list-entry",
            "list-of-structs",
            "whole-block",
            "undeclared",
            "no-null",
            "not-config",
        ],
    )
    def test_the_schema_decides_which_null_is_refused(self, path, value, refused):
        assert contract.refused_nulls(_contract("dfe-loader"), path, value) == refused

    def test_an_unconstrained_field_takes_a_null(self, tmp_path):
        mount = tmp_path / "dfe-loader"
        mount.mkdir()
        schema = {"type": "object", "properties": {"extra": {"description": "any value"}}}
        (mount / contract.SCHEMA_FILE).write_text(json.dumps(schema))

        assert (
            contract.refused_nulls(
                contract.load_contract("dfe-loader", tmp_path), "config.extra", None
            )
            == []
        )

    def test_with_no_contract_mounted_nothing_is_judged(self, tmp_path):
        absent = contract.load_contract("dfe-loader", tmp_path)

        assert contract.refused_nulls(absent, "config.routing.default_db", None) == []


_EXCEPTION = "config.server.tls.exception"


class TestJudge:
    """A config block is judged as the app would load it, inside maps and lists too."""

    @pytest.fixture(autouse=True)
    def _mounted(self, monkeypatch):
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(FIXTURES))

    @pytest.mark.parametrize(
        ("service", "config", "refused"),
        [
            # A misspelt key in a section that refuses unnamed keys.
            (
                "dfe-fetcher",
                {"sources": {"rest": {"acme": {"profile": "okta", "topc": "acme"}}}},
                ["config.sources.rest.acme.topc"],
            ),
            # Family keys on the map that holds instances by id.
            (
                "dfe-fetcher",
                {"sources": {"rest": {"enabled": True, "topic": "rest"}}},
                ["config.sources.rest.enabled", "config.sources.rest.topic"],
            ),
            ("dfe-loader", {"routing": {"default_db": None}}, ["config.routing.default_db"]),
            ("dfe-loader", {"buffer": {"flush_rows": "lots"}}, ["config.buffer.flush_rows"]),
            (
                "dfe-fetcher",
                {"extractors": {"vector": {"instances": [{"name": "a", "mode": "sidcar"}]}}},
                ["config.extractors.vector.instances[0].mode"],
            ),
            *(
                ("dfe-receiver", {"server": {"tls": {"exception": held}}}, [f"{_EXCEPTION}{key}"])
                for held, key in (
                    ("bogus", ""),
                    ({"typo": "x"}, ".typo"),
                    ({"name": None}, ".name"),
                )
            ),
        ],
    )
    def test_what_the_app_stops_on_is_refused(self, service, config, refused):
        assert list(contract.judge(contract.contract(service), config).refused) == refused

    @pytest.mark.parametrize(
        ("service", "config"),
        [
            ("dfe-fetcher", {"sources": {"rest": {"acme": {"profile": "okta", "topic": "a"}}}}),
            ("dfe-loader", {"buffer": {"flush_rows": 5000}, "routing": {"default_db": "dfe"}}),
            ("dfe-loader", {}),
            ("dfe-fetcher", {"extractors": {"vector": {"instances": [{"mode": "sidecar"}]}}}),
            ("dfe-receiver", {"server": {"tls": {"exception": "public-rest"}}}),
            ("dfe-receiver", {"server": {"tls": {"exception": {"name": "a"}}}}),
        ],
    )
    def test_a_config_the_app_loads_is_not_refused(self, service, config):
        assert contract.judge(contract.contract(service), config).refused == {}

    def test_an_unnamed_key_the_app_reads_past_is_only_undeclared(self):
        verdict = contract.judge(contract.contract("dfe-loader"), {"routing": {"made_up": 1}})

        assert (verdict.refused, verdict.undeclared) == ({}, ["config.routing.made_up"])

    def test_with_no_contract_mounted_nothing_is_judged(self, tmp_path):
        absent = contract.load_contract("dfe-fetcher", tmp_path)

        verdict = contract.judge(absent, {"sources": {"rest": {"enabled": True}}})

        assert (verdict.refused, verdict.undeclared) == ({}, [])


class TestEveryOverlayWriteRefusesWhatTheAppStopsOn:
    """The deploy repo's write path judges a deployed overlay, whichever caller wrote it."""

    OVERLAY = "dfe-loader-default-values"

    @pytest.fixture
    def crud(self, monkeypatch, tmp_path):
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(FIXTURES))
        return GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False))

    @staticmethod
    def _overlay(routing: dict) -> dict:
        return {
            "deploy": {"service": "dfe-loader", "instance": "default"},
            "config": {"routing": routing},
        }

    def test_a_raw_write_with_a_refused_null_commits_nothing(self, crud):
        crud.put("helmvars", self.OVERLAY, self._overlay({"default_db": "dfe"}), actor="alice")
        before = crud.head_revision()

        with pytest.raises(contract.RefusedConfigError) as refused:
            crud.put("helmvars", self.OVERLAY, self._overlay({"default_db": None}), actor="alice")
        with pytest.raises(contract.RefusedConfigError):
            crud.set_key(
                "helmvars", self.OVERLAY, "config.routing.source_to_table.edr", None, "alice"
            )
        # The ApplicationSet deploys a hand-named overlay too, so its deploy block decides.
        with pytest.raises(contract.RefusedConfigError):
            crud.put(
                "helmvars", "custom-loader-values", self._overlay({"default_db": None}), "alice"
            )

        assert refused.value.paths == ["config.routing.default_db"]
        assert crud.head_revision() == before
        assert crud.get("helmvars", self.OVERLAY)["config"]["routing"] == {"default_db": "dfe"}

    def test_a_raw_write_with_a_key_the_app_stops_on_commits_nothing(self, crud):
        crud.put("helmvars", self.OVERLAY, self._overlay({"default_db": "dfe"}), actor="alice")
        before = crud.head_revision()
        fetcher = {
            "deploy": {"service": "dfe-fetcher", "instance": "default"},
            "config": {"sources": {"rest": {"enabled": True}}},
        }

        with pytest.raises(contract.RefusedConfigError) as refused:
            crud.put("helmvars", "dfe-fetcher-default-values", fetcher, actor="alice")

        assert refused.value.paths == ["config.sources.rest.enabled"]
        assert crud.head_revision() == before

    @pytest.mark.parametrize(
        ("name", "doc"),
        [
            (
                OVERLAY,
                {
                    "deploy": {"service": "dfe-loader"},
                    "config": {"routing": {"org_id_field": None}},
                },
            ),
            (
                "dfe-loader-default-parked",
                {"deploy": {"service": "dfe-loader"}, "config": {"routing": {"default_db": None}}},
            ),
            (
                "platform-values",
                {"deploy": {"service": "not-an-app"}, "config": {"routing": {"default_db": None}}},
            ),
        ],
        ids=["optional-field", "parked-copy", "not-an-app"],
    )
    def test_a_null_the_app_takes_or_nothing_deploys_is_written(self, crud, name, doc):
        assert crud.put("helmvars", name, doc, actor="alice").changed is True

    def test_with_no_contract_mounted_the_write_passes_and_warns_once(self, monkeypatch, tmp_path):
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(tmp_path / "none"))
        crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False))
        warned: list[str] = []
        monkeypatch.setattr(contract, "_UNJUDGED", set())
        monkeypatch.setattr(contract.logger, "warning", lambda message, **_: warned.append(message))

        crud.put("helmvars", self.OVERLAY, self._overlay({"default_db": None, "x": 1}), actor="a")
        crud.put("helmvars", self.OVERLAY, self._overlay({"default_db": None, "x": 2}), actor="a")

        assert len(warned) == 1
        assert "no config contract is mounted" in warned[0]
