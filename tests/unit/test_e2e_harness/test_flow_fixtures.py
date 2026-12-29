#  Project:      dfe-engine
#  File:         tests/unit/test_e2e_harness/test_flow_fixtures.py
#  Purpose:      The flow fixture loader, the transport rule and the skip policy
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The flow suite's own machinery, checked without a deployment.

The live suite cannot run in CI, so what CAN be checked here is everything that
decides what it runs and what it lets pass: that each committed fixture parses,
that a malformed one is refused rather than quietly running a weaker case, and
that the skip policy fails a run on any skip a fixture did not declare.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import get_args

import httpx2
import pytest
import yaml

from dfe_engine.appmgmt import catalogue
from dfe_engine.settings import DFESettings
from dfe_engine.source.flow import FlowError, resolve_flow, runs_per_source_apps
from dfe_engine.source.models import Source
from dfe_engine.transport import SourceTransport
from tests.e2e.flows import shapes, test_flows
from tests.e2e.flows.conftest import (
    FlowEngine,
    Forge,
    held_review,
    merge_review,
    undeclared_skips,
)

# What a deployment of the whole catalogue offers, so a case about the transport
# rule is not also making a statement about which apps are deployed.
EVERY_APP = tuple(catalogue.APP_CATALOGUE)

# The apps a deployment runs one of per source, read off the manifest rather than
# listed, which is how the rule stays free of an app name.
PER_CONFIG = tuple(
    name
    for name, app in catalogue.APP_CATALOGUE.items()
    if app.multiplicity is catalogue.Multiplicity.PER_CONFIG
)


class TestTheCommittedFixtures:
    def test_every_shape_parses(self) -> None:
        loaded = shapes.load_shapes()
        assert {s.name for s in loaded} == {
            "archived",
            "catalogue",
            "default-flow",
            "fetcher-plain",
            "fetcher-transform",
            "multi-destination",
            "receiver-plain",
            "receiver-transform",
        }

    def test_every_shape_says_what_it_proves(self) -> None:
        for shape in shapes.load_shapes():
            assert shape.description, f"{shape.name}: expect.yaml carries no description"

    def test_a_transformed_source_ships_the_program_it_runs(self) -> None:
        for shape in shapes.load_shapes():
            if any("transform" in s for s in shape.sources):
                assert shape.transform_file, f"{shape.name}: no program for its transform"

    def test_a_transformed_source_expects_a_marker_only_the_program_sets(self) -> None:
        # Without one, an untransformed row satisfies the landing assertion on its
        # own and the transform hop is never actually proved.
        for shape in shapes.load_shapes():
            for declared in shape.sources:
                if "transform" not in declared:
                    continue
                expectation = next(e for e in shape.expect if e.source == declared["source"])
                assert expectation.marker, f"{shape.name}: {declared['source']} expects no marker"

    def test_every_created_source_names_a_meta_schema(self) -> None:
        # A source with no schema reference cannot be deployed: the engine refuses
        # POST /sources/{name}/deploy with no_schema, so the case never reaches
        # the flow it exists to prove.
        for shape in shapes.load_shapes():
            for declared in shape.sources:
                schema = declared.get("schema") or {}
                assert schema.get("meta_schema"), f"{shape.name}: {declared['source']}"
                assert schema.get("meta_schema_version"), f"{shape.name}: {declared['source']}"

    def test_no_match_rule_carries_the_json_column_prefix(self) -> None:
        # The receiver splits the match field on '.' and walks the raw payload, so
        # a '_json.' prefix is a first segment no record has and the rule is dead.
        for shape in shapes.load_shapes():
            for declared in shape.sources:
                field = (declared.get("match") or {}).get("field", "")
                assert not field.startswith("_json."), f"{shape.name}: {field}"


class TestAMalformedFixtureIsRefused:
    def _write(self, root: Path, name: str, source: dict, expect: dict) -> Path:
        directory = root / name
        directory.mkdir()
        (directory / "source.yaml").write_text(yaml.safe_dump(source), encoding="utf-8")
        (directory / "expect.yaml").write_text(yaml.safe_dump(expect), encoding="utf-8")
        return directory

    def test_a_receiver_shape_without_a_payload(self, tmp_path: Path) -> None:
        directory = self._write(
            tmp_path,
            "bad",
            {"sources": [{"source": "a", "match": {"field": "f", "value": "a"}}]},
            {"origin": "receiver", "expect": [{"source": "a", "table": "a"}]},
        )
        with pytest.raises(shapes.FixtureError, match=r"payload\.ndjson"):
            shapes.load_shape(directory)

    def test_a_fetcher_shape_that_posts_a_payload(self, tmp_path: Path) -> None:
        directory = self._write(
            tmp_path,
            "bad",
            {"sources": [{"source": "a", "fetcher": {"source_type": "crates_io"}}]},
            {"origin": "fetcher", "expect": [{"source": "a", "table": "a"}]},
        )
        (directory / "payload.ndjson").write_text('{"a": 1}\n', encoding="utf-8")
        with pytest.raises(shapes.FixtureError, match="posts nothing"):
            shapes.load_shape(directory)

    def test_an_expectation_for_a_source_nothing_creates(self, tmp_path: Path) -> None:
        directory = self._write(
            tmp_path,
            "bad",
            {"sources": [{"source": "a", "match": {"field": "f", "value": "a"}}]},
            {"origin": "receiver", "expect": [{"source": "b", "table": "b"}]},
        )
        (directory / "payload.ndjson").write_text('{"f": "a"}\n', encoding="utf-8")
        with pytest.raises(shapes.FixtureError, match=r"which source\.yaml does not create"):
            shapes.load_shape(directory)

    def test_a_transform_with_no_program(self, tmp_path: Path) -> None:
        directory = self._write(
            tmp_path,
            "bad",
            {
                "sources": [
                    {
                        "source": "a",
                        "match": {"field": "f", "value": "a"},
                        "transform": {"engine": "vrl"},
                    }
                ]
            },
            {"origin": "receiver", "expect": [{"source": "a", "table": "a"}]},
        )
        (directory / "payload.ndjson").write_text('{"f": "a"}\n', encoding="utf-8")
        with pytest.raises(shapes.FixtureError, match="must ship the program"):
            shapes.load_shape(directory)

    def test_a_skip_declared_against_a_transport_that_does_not_exist(self, tmp_path: Path) -> None:
        directory = self._write(
            tmp_path,
            "bad",
            {"sources": [{"source": "a", "match": {"field": "f", "value": "a"}}]},
            {
                "origin": "receiver",
                "expected_skip": {"grpc": "wrong vocabulary"},
                "expect": [{"source": "a", "table": "a"}],
            },
        )
        (directory / "payload.ndjson").write_text('{"f": "a"}\n', encoding="utf-8")
        with pytest.raises(shapes.FixtureError, match="unknown transport"):
            shapes.load_shape(directory)

    def test_an_empty_fixture_tree(self, tmp_path: Path) -> None:
        with pytest.raises(shapes.FixtureError, match="no flow fixtures"):
            shapes.load_shapes(tmp_path)


class TestTheTransportRule:
    def test_both_asks_for_each_transport_once(self) -> None:
        assert shapes.transports_for("both") == ("bus", "direct")

    def test_a_deployment_word_maps_to_one_source_word(self) -> None:
        assert shapes.transports_for("kafka") == ("bus",)
        assert shapes.transports_for("grpc") == ("direct",)

    def test_an_unknown_request_is_refused(self) -> None:
        with pytest.raises(ValueError, match="expected"):
            shapes.transports_for("rabbit")

    def test_the_archived_shape_runs_wherever_the_archiver_does(self) -> None:
        # What an app carries is apps.yaml data, so the fixture follows the manifest
        # rather than carrying its own opinion of the archiver's transports.
        archiver = catalogue.APP_CATALOGUE["dfe-archiver"]
        archived = next(s for s in shapes.load_shapes() if s.name == "archived")
        for transport in shapes.transports_for("both"):
            carries = archiver.carries(transport)
            # A deployment that carries this transport, so the archiver is the
            # only thing left that can refuse the shape.
            assert (archived.skip_reason(transport) is None) is carries
            assert (archived.refusal(transport, (transport,), EVERY_APP) is None) is carries

    def test_a_transport_the_deployment_does_not_carry_refuses_every_shape(self) -> None:
        # The bus profiles bind the loader to the topic, so nothing serves a direct
        # source there whatever the shape asks for.
        for shape in shapes.load_shapes():
            assert shape.refusal("direct", ("bus",), EVERY_APP) == "asks for the direct transport"
            assert shape.refusal("bus", ("direct",), EVERY_APP) == "asks for the bus transport"

    def test_a_shape_the_deployment_can_run_is_not_refused(self) -> None:
        plain = next(s for s in shapes.load_shapes() if s.name == "receiver-plain")

        for transport in shapes.transports_for("both"):
            assert plain.refusal(transport, (transport,), EVERY_APP) is None

    def test_the_catalogue_shape_runs_wherever_the_elastic_transform_does(self) -> None:
        # Every catalogue entry runs a dfe-transform-elastic of its own.
        elastic = catalogue.APP_CATALOGUE["dfe-transform-elastic"]
        entry = next(s for s in shapes.load_shapes() if s.name == "catalogue")
        for transport in get_args(SourceTransport):
            runs = elastic.carries(transport) and runs_per_source_apps(transport)
            assert (entry.skip_reason(transport) is None) is runs


class TestAnAppTheDeploymentDoesNotDeploy:
    def _without(self, service: str) -> tuple[str, ...]:
        return tuple(a for a in EVERY_APP if a != service)

    def test_a_fetcher_shape_is_refused_where_no_fetcher_is_deployed(self) -> None:
        fetchers = [s for s in shapes.load_shapes() if s.origin == "fetcher"]
        assert fetchers, "no fetcher-origin shape left to check"
        offered = self._without("dfe-fetcher")
        for shape in fetchers:
            for transport in shapes.transports_for("both"):
                declared = shape.refusal(transport, (transport,), offered)
                assert declared == "does not deploy dfe-fetcher", f"{shape.name}: {declared}"

    def test_the_declared_substring_is_the_engine_refusal(self) -> None:
        # The live case asserts this substring against the engine's own 422, so a
        # reworded refusal has to fail here rather than on a deployment.
        fetcher = next(s for s in shapes.load_shapes() if s.origin == "fetcher")
        declared = str(fetcher.refusal("bus", ("bus",), self._without("dfe-fetcher")))

        with pytest.raises(FlowError, match=re.escape(declared)):
            resolve_flow(
                Source.model_validate({"source": "okta", "fetcher": {"source_type": "okta"}}),
                DFESettings(
                    env="dev",
                    transport={"default": "bus"},
                    deployment={"profile": "docker-slim"},
                ),
            )

    def test_a_deployment_that_deploys_one_is_untouched(self) -> None:
        for shape in shapes.load_shapes():
            for transport in shapes.transports_for("both"):
                if shape.skip_reason(transport):
                    continue
                assert shape.refusal(transport, (transport,), EVERY_APP) is None, shape.name

    def test_no_other_origin_reads_the_offer(self) -> None:
        # Only an origin with an app of its own is affected. The receiver is
        # stack-wide and every deployment runs one.
        for shape in shapes.load_shapes():
            if shape.origin == "fetcher":
                continue
            for transport in shapes.transports_for("both"):
                declared = shape.refusal(transport, (transport,), self._without("dfe-fetcher"))
                assert declared == shape.refusal(transport, (transport,), EVERY_APP), shape.name

    def test_the_transport_refusal_still_wins(self) -> None:
        # A transport the deployment does not carry refuses every shape, so it is
        # the reason reported even where the app is missing too.
        fetcher = next(s for s in shapes.load_shapes() if s.origin == "fetcher")
        declared = fetcher.refusal("direct", ("bus",), self._without("dfe-fetcher"))
        assert declared == "asks for the direct transport"


class TestADeploymentThatCannotRunAPerSourceApp:
    """Compose creates no app at run time and the direct transport carries none, so
    a shape that needs its own instance is refused rather than stored and never run."""

    REFUSED = {
        "bus": "would be saved and never run",
        "direct": "Sources that need a per-source app",
    }

    def _needing(self) -> list[shapes.FlowShape]:
        return [s for s in shapes.load_shapes() if s.per_config_apps(PER_CONFIG)]

    def test_every_shape_needing_one_is_refused(self) -> None:
        needing = self._needing()
        assert {s.name for s in needing} == {
            "fetcher-plain",
            "fetcher-transform",
            "receiver-transform",
        }
        for shape in needing:
            for transport in shapes.transports_for("both"):
                declared = shape.refusal(
                    transport, (transport,), EVERY_APP, PER_CONFIG, applies_routing=False
                )
                assert declared == self.REFUSED[transport], f"{shape.name}: {declared}"

    def test_a_shape_needing_none_is_untouched(self) -> None:
        for shape in shapes.load_shapes():
            if shape.per_config_apps(PER_CONFIG):
                continue
            for transport in shapes.transports_for("both"):
                assert shape.refusal(
                    transport, (transport,), EVERY_APP, PER_CONFIG, applies_routing=False
                ) == shape.refusal(transport, (transport,), EVERY_APP), shape.name

    @pytest.mark.parametrize(
        ("transport", "refused"), [("bus", None), ("direct", REFUSED["direct"])]
    )
    def test_a_target_that_applies_routing_refuses_them_on_direct_alone(
        self, refused: str | None, transport: str
    ) -> None:
        for shape in self._needing():
            declared = shape.refusal(
                transport, (transport,), EVERY_APP, PER_CONFIG, applies_routing=True
            )
            assert declared == refused, shape.name

    @pytest.mark.parametrize("transport", ["bus", "direct"])
    def test_the_declared_substring_is_the_engine_refusal(self, transport: str) -> None:
        # The live case asserts this substring against the engine's own 422, so a
        # reworded refusal has to fail here rather than on a deployment.
        shape = next(s for s in shapes.load_shapes() if s.name == "fetcher-plain")
        declared = str(
            shape.refusal(transport, (transport,), EVERY_APP, PER_CONFIG, applies_routing=False)
        )

        with pytest.raises(FlowError, match=re.escape(declared)):
            resolve_flow(
                Source.model_validate({"source": "okta", "fetcher": {"source_type": "okta"}}),
                DFESettings(
                    env="dev",
                    transport={"default": transport},
                    deployment={"profile": "docker-single", "target": "docker"},
                ),
            )


class TestADeploymentThatAppliesNoRouting:
    """A Compose stack accepts a source and never routes it, so the case cannot land."""

    def test_every_receiver_shape_skips(self) -> None:
        routed = [s for s in shapes.load_shapes() if s.origin == "receiver"]
        assert {s.name for s in routed} == {
            "archived",
            "multi-destination",
            "receiver-plain",
            "receiver-transform",
        }
        for shape in routed:
            assert "applies no engine routing to its running apps" in str(
                shape.unrouted_reason(False)
            ), shape.name

    def test_the_catch_all_and_the_catalogue_still_run(self) -> None:
        # Neither needs a running app to pick up new routing: an unmatched record
        # takes the flow the deployment already runs, and the catalogue case
        # asserts what the entry compiled to.
        for name in ("default-flow", "catalogue"):
            shape = next(s for s in shapes.load_shapes() if s.name == name)
            assert shape.unrouted_reason(False) is None

    def test_a_fetcher_shape_is_left_to_the_refusal(self) -> None:
        # No Compose tier deploys a fetcher, so the deployment refuses the source
        # outright and that refusal is the assertion.
        for shape in shapes.load_shapes():
            if shape.origin != "fetcher":
                continue
            assert shape.unrouted_reason(False) is None, shape.name

    def test_a_deployment_that_applies_it_skips_nothing(self) -> None:
        for shape in shapes.load_shapes():
            assert shape.unrouted_reason(True) is None, shape.name

    def test_the_skip_is_one_the_policy_accepts(self) -> None:
        plain = next(s for s in shapes.load_shapes() if s.name == "receiver-plain")
        reason = str(plain.unrouted_reason(False))

        assert undeclared_skips([("flows::receiver-plain-bus", reason)]) == []


class TestTheSkipPolicy:
    def test_a_declared_skip_passes(self) -> None:
        assert (
            undeclared_skips([("a::b", f"{shapes.EXPECTED_SKIP} the archiver is bus only")]) == []
        )

    def test_anything_else_fails_the_run(self) -> None:
        skips = [("a::b", "clickhouse-connect is not installed")]
        assert undeclared_skips(skips) == skips


class TestTheNamesTheDeploymentGives:
    def test_the_catalogue_entry_fills_in_at_run_time(self) -> None:
        catalogue = next(s for s in shapes.load_shapes() if s.name == "catalogue")
        filled = catalogue.expect[0].substitute(entry="auth")
        assert filled.source == "auth"
        assert filled.table == "auth"
        assert filled.topic == "auth_land"
        assert filled.destination == "dfe-transform-elastic-auth"

    def test_the_catch_all_fills_in_from_whatever_the_release_calls_it(self) -> None:
        # The name is moving from `default` to `main`, so the fixture must carry
        # neither: the run reads routing.default_source off the deployment.
        default_flow = next(s for s in shapes.load_shapes() if s.name == "default-flow")

        for name in ("default", shapes.CATCHALL):
            filled = default_flow.expect[0].substitute(catchall=name)
            assert filled.source == name
            assert filled.table == name
            assert filled.topic == f"{name}_land"

    def test_no_fixture_hardcodes_a_catch_all_name(self) -> None:
        for shape in shapes.load_shapes():
            for expectation in shape.expect:
                assert expectation.table not in ("default", shapes.CATCHALL), (
                    f"{shape.name}: {expectation.table} is the catch-all's name, which "
                    "belongs to the deployment - write {catchall}"
                )


# --- a deployment that holds writes for review ---------------------------------------------

LINK = "http://dfe-forgejo.forgejo.svc.cluster.local:3000/dfe-admin/deploy/pulls/7"
FORGE_USER, FORGE_PASSWORD = "dfe-admin", "forge-pass-0123456789"
# What the engine's deploy record carries once the deploy applied.
APPLIED = {
    "applied": True,
    "version": "1.0.0",
    "topics_ensured": ["s_land"],
    "apps_synced": [],
    "apps_sync_error": None,
}


class _Served:
    """A loopback server answering from a function of (method, path, body, login)."""

    def __init__(self, answer) -> None:
        served = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                # Recorded before the reply, so a client that has its answer sees the call.
                served.calls.append((self.command, self.path))
                status, headers, document = answer(
                    self.command, self.path, body, self.headers.get("Authorization", "")
                )
                payload = json.dumps(document).encode() if document is not None else b""
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._serve()

            def do_POST(self) -> None:
                self._serve()

            def do_PUT(self) -> None:
                self._serve()

            def do_DELETE(self) -> None:
                self._serve()

        self.calls: list[tuple[str, str]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _Forge:
    """The slice of forgejo the flow suite merges through: pulls, merge, and its refusals."""

    def __init__(self, busy: int = 0) -> None:
        self.busy = busy
        self.pulls: dict[int, str] = {}
        self.merges = 0
        self.server = _Served(self.answer)

    @property
    def forge(self) -> Forge:
        return Forge(self.server.url, FORGE_USER, FORGE_PASSWORD)

    def open(self, index: int) -> str:
        self.pulls[index] = "open"
        return LINK.replace("/7", f"/{index}")

    def answer(self, method, path, body, login):
        wanted = "Basic " + base64.b64encode(f"{FORGE_USER}:{FORGE_PASSWORD}".encode()).decode()
        if login != wanted:
            # As forgejo does, the refusal quotes the login it was sent.
            return 401, {}, {"message": f"user does not exist [{login}]"}
        found = re.fullmatch(r"/api/v1/repos/dfe-admin/deploy/pulls/(\d+)(/merge)?", path)
        if found is None:
            return 404, {}, {"message": "not found"}
        index = int(found[1])
        state = self.pulls.get(index)
        if state is None:
            return 404, {}, {"message": "pull does not exist"}
        if method == "GET":
            return (
                200,
                {},
                {"merged": state == "merged", "state": "closed" if state != "open" else state},
            )
        self.merges += 1
        if state != "open":
            return 405, {}, {"message": f"pull request is {state}"}
        if self.busy > 0:
            self.busy -= 1
            return 405, {}, {"message": "Please try again later"}
        self.pulls[index] = "merged"
        return 200, {}, None


class TestWhichRepliesWereHeld:
    HEADERS = {"X-DFE-Review-Required": "true", "X-DFE-PR-Url": LINK}

    @pytest.mark.parametrize(
        ("response", "link"),
        [
            pytest.param(httpx2.Response(202, headers=HEADERS), LINK, id="headers-only"),
            pytest.param(
                httpx2.Response(200, json={"review_required": True, "pr_url": LINK}),
                LINK,
                id="write-result-body",
            ),
            pytest.param(
                httpx2.Response(202, headers={"X-DFE-Review-Required": "true"}), "", id="no-link"
            ),
            pytest.param(httpx2.Response(201, json={"source": "s1"}), None, id="direct-write"),
            pytest.param(
                httpx2.Response(200, json={"review_required": False, "pr_url": LINK}),
                None,
                id="body-says-false",
            ),
            pytest.param(httpx2.Response(204), None, id="no-body"),
        ],
    )
    def test_a_reply_that_names_a_review_is_held(self, response, link) -> None:
        assert held_review(response) == link


class TestMergingAHeldReview:
    @pytest.fixture
    def forge(self) -> Iterator[_Forge]:
        forge = _Forge()
        yield forge
        forge.server.close()

    def test_the_pull_is_merged_on_the_forwarded_forge_not_the_host_the_link_names(
        self, forge: _Forge
    ) -> None:
        link = forge.open(7)

        assert merge_review(forge.forge, link) == "merged (200)"
        assert forge.pulls[7] == "merged"

    def test_a_forge_still_checking_the_branch_is_retried_until_it_takes_the_merge(
        self, forge: _Forge
    ) -> None:
        forge.busy = 2

        assert merge_review(forge.forge, forge.open(7), interval=0.0) == "merged (200)"
        assert forge.merges == 3

    def test_a_pull_somebody_already_merged_is_merged(self, forge: _Forge) -> None:
        forge.open(7)
        forge.pulls[7] = "merged"

        assert "already merged" in merge_review(forge.forge, LINK, interval=0.0)

    @pytest.mark.parametrize(
        ("state", "said"),
        [("closed", "closed without being merged"), (None, "404")],
        ids=["closed-unmerged", "no-such-pull"],
    )
    def test_a_review_that_cannot_be_merged_fails_the_case_and_says_why(
        self, forge: _Forge, state: str | None, said: str
    ) -> None:
        if state:
            forge.pulls[7] = state

        with pytest.raises(pytest.fail.Exception, match=said):
            merge_review(forge.forge, LINK, interval=0.0)

    def test_a_wrong_login_fails_at_once_and_its_reply_never_shows_the_password(
        self, forge: _Forge
    ) -> None:
        forge.open(7)
        wrong = Forge(forge.server.url, FORGE_USER, FORGE_PASSWORD + "-wrong")

        with pytest.raises(pytest.fail.Exception, match="401") as refused:
            merge_review(wrong, LINK)

        assert wrong.password not in str(refused.value)
        assert forge.merges == 0

    def test_a_forge_that_never_answers_fails_at_the_deadline(self) -> None:
        with pytest.raises(pytest.fail.Exception, match=r"within 0s.*did not answer"):
            merge_review(Forge("http://127.0.0.1:9", "u", "p"), LINK, deadline=0.0, interval=0.0)

    def test_with_no_forge_named_the_case_fails_saying_it_cannot_be_reached(self) -> None:
        with pytest.raises(pytest.fail.Exception, match="DFE_E2E_FORGE_URL is unset"):
            merge_review(None, LINK)

    def test_a_link_that_names_no_pull_fails_the_case(self, forge: _Forge) -> None:
        with pytest.raises(pytest.fail.Exception, match="names no pull request"):
            merge_review(forge.forge, "http://forge/dfe-admin/deploy")


class _Engine:
    """The engine's source routes, on a deployment that holds writes for review or commits them.

    A held create shows once its pull merged, and a held deploy is applied by the converge
    tick a few reads after its pull merged, as the real engine does.
    """

    def __init__(self, forge: _Forge | None, *, held: bool) -> None:
        self.forge, self.held = forge, held
        self.sources: dict[str, int] = {}
        self.deploys: dict[str, int] = {}
        self.reads_since_merge: dict[str, int] = {}
        self.server = _Served(self.answer)

    def _review(self) -> tuple[dict[str, str], str]:
        assert self.forge is not None
        link = self.forge.open(len(self.forge.pulls) + 1)
        return {"X-DFE-Review-Required": "true", "X-DFE-PR-Url": link}, link

    def _merged(self, index: int | None) -> bool:
        return index is None or (self.forge is not None and self.forge.pulls[index] == "merged")

    def answer(self, method, path, body, login):
        route = path.removeprefix("/api/v1")
        if method == "POST" and route == "/sources":
            name = body["source"]
            if not self.held:
                self.sources[name] = 0
                return 201, {}, {"source": name}
            headers, link = self._review()
            self.sources[name] = int(link.rsplit("/", 1)[1])
            return 202, headers, {"source": name, "review_required": True, "pr_url": link}
        if method == "POST" and route.endswith("/deploy"):
            name = route.split("/")[2]
            if not self.held:
                return 200, {}, {**APPLIED, "topics_ensured": []}
            headers, link = self._review()
            self.deploys[name] = int(link.rsplit("/", 1)[1])
            held = {"applied": False, "version": "1.0.0", "review_required": True, "pr_url": link}
            return 200, headers, held
        if method == "GET" and route.startswith("/sources/"):
            name = route.rsplit("/", 1)[1]
            if name not in self.sources or not self._merged(self.sources[name] or None):
                return 404, {}, {"message": "not found"}
            applied = name not in self.deploys
            if not applied and self._merged(self.deploys[name]):
                self.reads_since_merge[name] = self.reads_since_merge.get(name, 0) + 1
                applied = self.reads_since_merge[name] > 2
            record = {**APPLIED, "applied": applied}
            return 200, {}, {"versions": {"1.0.0": {"source_deployment": record}}}
        if method == "DELETE":
            name = route.rsplit("/", 1)[1]
            if not self.held:
                return 200, {}, {"source": name}
            headers, link = self._review()
            return 200, headers, {"source": name, "review_required": True, "pr_url": link}
        return 404, {}, {"message": f"unscripted {method} {path}"}


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """poll_until sleeps two seconds between reads, which a case about its outcome does not need."""
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


@pytest.fixture
def held_deployment(no_waiting) -> Iterator[tuple[FlowEngine, _Forge, _Engine]]:
    forge = _Forge()
    fake = _Engine(forge, held=True)
    engine = FlowEngine(base=fake.server.url, user="admin", password="pw", verify=False, token="t")
    engine.forge = forge.forge
    yield engine, forge, fake
    fake.server.close()
    forge.server.close()


class TestAWriteTheDeploymentHeld:
    def test_a_held_create_is_merged_and_waited_for_until_the_source_reads_back(
        self, held_deployment
    ) -> None:
        engine, forge, fake = held_deployment

        response = engine.write(
            "POST", "/sources", {"source": "s1"}, landed=engine.source_read("s1")
        )

        assert response.status_code == 202
        assert forge.pulls == {1: "merged"}
        assert ("GET", "/api/v1/sources/s1") in fake.server.calls

    def test_a_direct_write_makes_no_forge_call_and_no_wait(self, no_waiting) -> None:
        forge = _Forge()
        fake = _Engine(forge, held=False)
        engine = FlowEngine(
            base=fake.server.url, user="admin", password="pw", verify=False, token="t"
        )
        engine.forge = forge.forge
        try:
            response = engine.write(
                "POST", "/sources", {"source": "s1"}, landed=engine.source_read("s1")
            )
        finally:
            fake.server.close()
            forge.server.close()

        assert response.status_code == 201
        assert forge.server.calls == []
        assert fake.server.calls == [("POST", "/api/v1/sources")]

    def test_a_held_write_with_no_forge_named_fails_the_case(self, held_deployment) -> None:
        engine, _forge, _fake = held_deployment
        engine.forge = None

        with pytest.raises(pytest.fail.Exception, match="DFE_E2E_FORGE_URL is unset"):
            engine.write("POST", "/sources", {"source": "s1"})

    def test_a_write_the_engine_never_shows_fails_after_the_merge(self, held_deployment) -> None:
        engine, forge, _fake = held_deployment

        with pytest.raises(AssertionError, match="to show POST /sources after its review merged"):
            engine.write(
                "POST", "/sources", {"source": "s1"}, landed=lambda _held: False, deadline=0.0
            )

        assert forge.pulls == {1: "merged"}

    def test_a_held_deploy_reads_the_record_the_engine_wrote_when_it_applied(
        self, held_deployment
    ) -> None:
        engine, forge, fake = held_deployment
        engine.write("POST", "/sources", {"source": "s1"}, landed=engine.source_read("s1"))

        deployed = engine.deploy("s1")

        assert deployed["applied"] is True
        assert deployed["topics_ensured"] == ["s_land"]
        assert forge.pulls == {1: "merged", 2: "merged"}

    def test_a_direct_deploy_answers_as_it_always_did(self, no_waiting) -> None:
        fake = _Engine(None, held=False)
        engine = FlowEngine(
            base=fake.server.url, user="admin", password="pw", verify=False, token="t"
        )
        try:
            deployed = engine.deploy("s1")
        finally:
            fake.server.close()

        assert deployed == {**APPLIED, "topics_ensured": []}


class TestTheFlowCasesOnADeploymentThatHoldsWrites:
    @pytest.mark.parametrize("held", [False, True], ids=["direct", "held"])
    def test_every_source_of_a_shape_is_created_and_deployed_either_way(
        self, no_waiting, held: bool
    ) -> None:
        forge = _Forge()
        fake = _Engine(forge, held=held)
        engine = FlowEngine(
            base=fake.server.url, user="admin", password="pw", verify=False, token="t"
        )
        engine.forge = forge.forge
        shape = next(s for s in shapes.load_shapes() if s.origin == "receiver")
        try:
            deploys = test_flows._create_and_deploy(engine, shape, "direct")
        finally:
            fake.server.close()
            forge.server.close()

        assert len(deploys) == len(shape.sources)
        assert all(deploy["applied"] for deploy in deploys)
        # One review for each create and one for each deploy where the engine holds, none where it commits.
        assert len(forge.pulls) == (2 * len(shape.sources) if held else 0)
        assert all(state == "merged" for state in forge.pulls.values())

    def test_a_deleted_source_the_engine_held_is_merged_too(self, held_deployment) -> None:
        engine, forge, _fake = held_deployment

        test_flows._delete(engine, ("s1",))

        assert forge.pulls == {1: "merged"}
