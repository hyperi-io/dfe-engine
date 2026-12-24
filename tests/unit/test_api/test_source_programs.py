#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_source_programs.py
#  Purpose:      A source carries its transform programs, and the overlay follows it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A transform's programs are versioned with the source that runs them.

Real API and real local deploy repos.
"""

import json

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.appmgmt import appconfig, derived
from dfe_engine.gitcrud.engine import get_path, set_path
from dfe_engine.governance.policies import PolicyStore
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.source import catalogue as source_catalogue
from dfe_engine.source.catalogue import load_source_catalogue
from dfe_engine.source.registry import SourceRegistry
from dfe_engine.yaml_utils import literal_block
from tests.support.held_callers import caller_in_group
from tests.unit.test_api.test_app_contracts import _wire
from tests.unit.test_api.test_governed_ops import _scoped_headers

SOURCE = "edge"
SOURCES = "/api/v1/sources"
APP = f"/api/v1/apps/dfe-transform-vrl/{SOURCE}"
FILES = f"{APP}/files/transforms"
OVERLAY = f"dfe-transform-vrl-{SOURCE}-values"
FIRST = {"name": "000_parse.vrl", "content": ".a = 1\n"}
SECOND = {"name": "000_parse.vrl", "content": ".a = 2\n"}
# A trailing space keeps a body out of block style, so it compares as it was stored.
PLAIN_A = {"name": "000_parse.vrl", "content": ".a = 1 \n"}
PLAIN_B = {"name": "000_parse.vrl", "content": ".a = 2 \n"}


def _body(programs: list[dict] | None = None, **extra) -> dict:
    transform: dict = {"engine": "vrl"}
    if programs is not None:
        transform["programs"] = programs
    return {
        "source": SOURCE,
        "match": {"field": "tags.collector.type", "value": SOURCE},
        "transform": transform,
        **extra,
    }


def _create(client, headers, programs: list[dict] | None = None):
    return client.post(SOURCES, json=_body(programs), headers=headers)


def _edit(client, headers, body: dict):
    return client.put(f"{SOURCES}/{SOURCE}", json=body, headers=headers)


def _deploy(client, headers, version: str) -> None:
    """Mark a version deployed, as a source deploy does, and bring the apps into step."""
    _registries["source"].set_deployed_version(SOURCE, version)
    resp = client.post(f"{SOURCES}/reconcile-apps", headers=headers)
    assert resp.status_code == 200, resp.text


def _stored(version: str | None = None) -> list[dict] | None:
    source = _registries["source"].get_source(SOURCE)
    transform = source.version(version or source.current).transform
    if transform.programs is None:
        return None
    return [program.model_dump() for program in transform.programs]


def _rendered(gc) -> list[dict]:
    """The programs the instance's overlay carries."""
    found = get_path(gc.get("helmvars", OVERLAY), "fileSets.transforms.files", default=[])
    return [dict(entry) for entry in found]


def test_an_imported_source_arrives_with_its_program(client, app, admin_headers, tmp_path):
    _wire(app, tmp_path / "first")
    assert _create(client, admin_headers, [FIRST]).status_code == 201
    exported = client.get(f"{SOURCES}/{SOURCE}/export", headers=admin_headers)
    assert exported.status_code == 200, exported.text
    assert client.delete(f"{SOURCES}/{SOURCE}", headers=admin_headers).status_code == 200
    second = _wire(app, tmp_path / "second")

    imported = client.post(f"{SOURCES}/import", json=exported.json(), headers=admin_headers)
    assert imported.status_code == 201, imported.text
    _deploy(client, admin_headers, imported.json()["version"])

    assert _rendered(second) == [FIRST]


@pytest.mark.parametrize(
    ("change", "kept"),
    [
        pytest.param({"transform": {"engine": "vrl"}}, [FIRST], id="programs-left-out"),
        pytest.param({"transform": {"engine": "vrl", "programs": []}}, [], id="empty-clears"),
        pytest.param({"transform": None}, None, id="no-transform"),
    ],
)
def test_what_an_edit_does_to_the_stored_programs(
    client, app, admin_headers, tmp_path, change, kept
):
    _wire(app, tmp_path)
    _create(client, admin_headers, [FIRST])

    resp = _edit(client, admin_headers, _body() | change)

    assert resp.status_code == 200, resp.text
    source = _registries["source"].get_source(SOURCE)
    transform = source.version(source.current).transform
    assert (None if transform is None else _stored()) == kept


@pytest.mark.parametrize("engine", ["external", "elastic", "vector"])
def test_another_engine_starts_with_no_programs(client, app, admin_headers, tmp_path, engine):
    _wire(app, tmp_path)
    _create(client, admin_headers, [FIRST])

    resp = _edit(client, admin_headers, _body() | {"transform": {"engine": engine}})

    assert resp.status_code == 200, resp.text
    assert _stored() is None


def test_an_edit_naming_no_transform_keeps_the_programs(client, app, admin_headers, tmp_path):
    _wire(app, tmp_path)
    _create(client, admin_headers, [FIRST])
    body = _body(description="renamed")
    del body["transform"]

    assert _edit(client, admin_headers, body).status_code == 200

    assert _stored() == [FIRST]


def test_each_version_renders_its_own_programs(client, app, admin_headers, tmp_path):
    gc = _wire(app, tmp_path)
    _create(client, admin_headers, [FIRST])
    _deploy(client, admin_headers, "1.0.0")
    assert _rendered(gc) == [FIRST]

    assert _edit(client, admin_headers, _body([SECOND])).status_code == 200
    assert (_stored("1.0.0"), _stored("2.0.0")) == ([FIRST], [SECOND])
    assert _rendered(gc) == [FIRST]

    _deploy(client, admin_headers, "2.0.0")
    assert _rendered(gc) == [SECOND]

    _deploy(client, admin_headers, "1.0.0")
    assert _rendered(gc) == [FIRST]


def test_the_file_endpoint_writes_the_sources_program(client, app, admin_headers, tmp_path):
    gc = _wire(app, tmp_path)
    _create(client, admin_headers, [FIRST])
    _deploy(client, admin_headers, "1.0.0")

    resp = client.put(
        f"{FILES}/{SECOND['name']}", json={"content": SECOND["content"]}, headers=admin_headers
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["source_version"] == "2.0.0"
    assert _stored() == [SECOND]
    read = client.get(f"{FILES}/{SECOND['name']}", headers=admin_headers)
    assert read.json()["content"] == SECOND["content"]
    assert _rendered(gc) == [FIRST]


def test_a_hand_edit_is_drift_and_is_synced_back(client, app, admin_headers, tmp_path):
    gc = _wire(app, tmp_path)
    _create(client, admin_headers, [FIRST])
    _deploy(client, admin_headers, "1.0.0")
    doc = gc.get("helmvars", OVERLAY)
    doc["fileSets"]["transforms"]["files"] = [SECOND]
    gc.put("helmvars", OVERLAY, doc, "someone", message="test: hand edit")

    status = client.get(f"{APP}/routing", headers=admin_headers)
    assert status.status_code == 200, status.text
    assert status.json()["drift"] is True
    client.post(f"{SOURCES}/reconcile-apps", headers=admin_headers)

    assert _rendered(gc) == [FIRST]


@pytest.mark.parametrize(
    ("programs", "status", "said"),
    [
        pytest.param(
            [{"name": "000.vrl", "content": 'get_env_var!("HOME")\n'}],
            400,
            "get_env_var",
            id="host-call",
        ),
        pytest.param([{"name": "../x.vrl", "content": "."}], 422, "../x.vrl", id="path"),
        pytest.param([{"name": "x.txt", "content": "."}], 422, "x.txt", id="suffix"),
        pytest.param([FIRST, FIRST], 422, "more than once", id="repeated"),
        pytest.param(
            [
                {"name": "a.vrl", "content": "#" * 300_000},
                {"name": "b.vrl", "content": "#" * 300_000},
            ],
            422,
            "'b.vrl' of 300000 bytes",
            id="set-over-the-cap",
        ),
    ],
)
def test_a_program_the_app_endpoint_would_refuse_is_refused_on_a_source(
    client, app, admin_headers, tmp_path, programs, status, said
):
    _wire(app, tmp_path)

    resp = _create(client, admin_headers, programs)

    assert resp.status_code == status, resp.text
    assert said in resp.text
    assert not _registries["source"].source_exists(SOURCE)


def test_an_engine_that_reads_no_authored_program_takes_none(client, app, admin_headers, tmp_path):
    _wire(app, tmp_path)
    body = _body()
    body["transform"] = {"engine": "elastic", "programs": [FIRST]}

    resp = client.post(SOURCES, json=body, headers=admin_headers)

    assert resp.status_code == 422, resp.text
    assert "takes no programs" in resp.text


class TestWritingAProgramNeedsTheAppConfigPermission:
    """``ingest_admin`` edits sources and holds no ``helmvars:write``."""

    @pytest.fixture
    def feeds(self, app, client, api_settings):
        return caller_in_group(app, api_settings, "feeds", roles=["ingest_admin"], org_ids=[])

    def test_creating_a_source_with_one(self, client, app, tmp_path, feeds):
        _wire(app, tmp_path)

        resp = feeds.request("POST", SOURCES, json=_body([FIRST]))

        assert resp.status_code == 403, resp.text
        assert not _registries["source"].source_exists(SOURCE)

    @pytest.mark.parametrize(
        "programs", [pytest.param([SECOND], id="changed"), pytest.param([], id="cleared")]
    )
    def test_changing_the_stored_ones(self, client, app, admin_headers, tmp_path, feeds, programs):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])

        resp = feeds.request("PUT", f"{SOURCES}/{SOURCE}", json=_body(programs))

        assert resp.status_code == 403, resp.text
        assert _stored() == [FIRST]

    def test_dropping_them_by_changing_engine(self, client, app, admin_headers, tmp_path, feeds):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])

        resp = feeds.request(
            "PUT", f"{SOURCES}/{SOURCE}", json=_body() | {"transform": {"engine": "vector"}}
        )

        assert resp.status_code == 403, resp.text
        assert _stored() == [FIRST]

    @pytest.mark.parametrize(
        "programs", [pytest.param(None, id="left-out"), pytest.param([FIRST], id="unchanged")]
    )
    def test_an_edit_that_leaves_them_as_they_are(
        self, client, app, admin_headers, tmp_path, feeds, programs
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])

        resp = feeds.request("PUT", f"{SOURCES}/{SOURCE}", json=_body(programs, description="x"))

        assert resp.status_code == 200, resp.text

    def test_importing_a_bundle_that_carries_one(self, client, app, admin_headers, tmp_path, feeds):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])
        bundle = client.get(f"{SOURCES}/{SOURCE}/export", headers=admin_headers).json()
        client.delete(f"{SOURCES}/{SOURCE}", headers=admin_headers)

        resp = feeds.request("POST", f"{SOURCES}/import", json=bundle)

        assert resp.status_code == 403, resp.text
        assert not _registries["source"].source_exists(SOURCE)


def _shown(caller) -> list[dict]:
    """The transform of every response that returns a source version."""
    detail = caller.get(f"{SOURCES}/{SOURCE}")
    assert detail.status_code == 200, detail.text
    current = detail.json()["current"]
    one = caller.get(f"{SOURCES}/{SOURCE}/versions/{current}")
    assert one.status_code == 200, one.text
    return [
        detail.json()["versions"][current]["transform"],
        detail.json()["transform"],
        one.json()["version"]["transform"],
    ]


class TestACallerWithoutTheAppConfigRead:
    """``ingest_admin`` reads sources and holds no ``helmvars:read``."""

    @pytest.fixture
    def feeds(self, app, client, api_settings):
        return caller_in_group(app, api_settings, "feeds", roles=["ingest_admin"], org_ids=[])

    def test_reads_the_source_without_its_program_text(
        self, client, app, admin_headers, tmp_path, feeds
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])

        for transform in _shown(feeds):
            assert transform["programs_withheld"] is True
            assert "programs" not in transform
            assert transform["engine"] == "vrl"

    def test_a_source_with_no_programs_is_not_marked(
        self, client, app, admin_headers, tmp_path, feeds
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers)

        for transform in _shown(feeds):
            assert "programs_withheld" not in transform

    def test_writing_back_what_it_read_keeps_the_programs(
        self, client, app, admin_headers, tmp_path, feeds
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])
        read = feeds.get(f"{SOURCES}/{SOURCE}").json()
        version = read["versions"][read["current"]]

        resp = feeds.put(
            f"{SOURCES}/{SOURCE}",
            json={
                "source": SOURCE,
                "match": version["match"],
                "transform": version["transform"],
                "description": "x",
            },
        )

        assert resp.status_code == 200, resp.text
        assert _stored() == [FIRST]

    def test_it_cannot_export_a_source_with_programs(
        self, client, app, admin_headers, tmp_path, feeds
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers, [FIRST])

        resp = feeds.get(f"{SOURCES}/{SOURCE}/export")

        assert resp.status_code == 403, resp.text
        assert FIRST["content"].strip() not in resp.text

    def test_it_exports_a_source_without_programs(
        self, client, app, admin_headers, tmp_path, feeds
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers)

        resp = feeds.get(f"{SOURCES}/{SOURCE}/export")

        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    "programs", [pytest.param([FIRST], id="with"), pytest.param(None, id="without")]
)
def test_a_caller_who_may_read_them_sees_no_marker(client, app, admin_headers, tmp_path, programs):
    _wire(app, tmp_path)
    _create(client, admin_headers, programs)
    client.headers.update(admin_headers)

    for transform in _shown(client):
        assert transform["programs"] == programs
        assert "programs_withheld" not in transform


def test_the_var_listing_withholds_program_text(client, app, api_settings, admin_headers, tmp_path):
    gc = _wire(app, tmp_path)
    doc = {"versions": {"1.0.0": {"transform": {"engine": "vrl", "programs": [FIRST]}}}}
    gc.put("sources", SOURCE, doc, "seed")
    reader = _scoped_headers(
        app, api_settings, username="varreader", role="var-reader", permissions=["sources:read"]
    )
    url = f"/api/v1/gitops/classes/sources/resources/{SOURCE}/vars"

    withheld = client.get(url, headers=reader)
    shown = client.get(url, headers=admin_headers)

    assert withheld.status_code == 200, withheld.text
    paths = {item["path"]: item["value"] for item in withheld.json()["items"]}
    assert paths["versions.1.0.0.transform.programs_withheld"] is True
    assert not [path for path in paths if "programs[" in path]
    assert "programs[0].content" in shown.text


@pytest.mark.parametrize(
    ("held", "programs"),
    [
        pytest.param([FIRST], [SECOND], id="changed"),
        pytest.param([FIRST], [], id="cleared"),
        pytest.param(None, [], id="cleared-from-unset"),
    ],
)
def test_a_governed_action_cannot_change_programs(
    client, app, admin_headers, tmp_path, held, programs
):
    gc = _wire(app, tmp_path)
    stored = {"1.0.0": {"transform": {"engine": "vrl", "programs": held}}}
    gc.put("sources", SOURCE, {"versions": stored}, "seed")
    wanted = {"1.0.0": {"transform": {"engine": "vrl", "programs": programs}}}
    change = {"cls": "sources", "name": SOURCE, "path": "versions", "value": wanted}
    action = {
        "name": "swap-program",
        "description": "swap",
        "required_action": "action:invoke:swap-program",
        "changes": [change],
    }
    created = client.post("/api/v1/governance/admin/actions", json=action, headers=admin_headers)
    before = gc.head_revision()

    resp = client.post("/api/v1/governance/actions/swap-program/invoke", headers=admin_headers)

    assert "may not change a source's programs" in created.text + resp.text
    assert resp.status_code >= 400, resp.text
    assert gc.head_revision() == before
    assert gc.get("sources", SOURCE)["versions"] == stored


class TestAProtectedProgramSet:
    """A caller who writes sources and app config, and holds no override."""

    @pytest.fixture
    def writer(self, app, client, api_settings):
        return _scoped_headers(
            app,
            api_settings,
            username="feedwriter",
            role="feed-writer",
            permissions=["source:read", "source:write", "helmvars:read", "helmvars:write"],
        )

    def _lock(self, client, admin_headers) -> None:
        resp = client.post(
            "/api/v1/governance/admin/policies",
            json={"name": "lock", "protected": ["helmvars:*:fileSets.transforms.files"]},
            headers=admin_headers,
        )
        assert resp.status_code < 300, resp.text

    def test_a_create_is_refused(self, client, app, admin_headers, tmp_path, writer):
        app.state.policy_store = PolicyStore(_wire(app, tmp_path))
        self._lock(client, admin_headers)

        resp = _create(client, writer, [FIRST])

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "protected_var"
        assert not _registries["source"].source_exists(SOURCE)

    @pytest.mark.parametrize(
        "programs", [pytest.param([SECOND], id="changed"), pytest.param([], id="cleared")]
    )
    def test_an_edit_of_a_deployed_one_is_refused(
        self, client, app, admin_headers, tmp_path, writer, programs
    ):
        app.state.policy_store = PolicyStore(_wire(app, tmp_path))
        _create(client, admin_headers, [FIRST])
        _deploy(client, admin_headers, "1.0.0")
        self._lock(client, admin_headers)

        resp = _edit(client, writer, _body(programs))

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "protected_var"
        assert _stored() == [FIRST]

    def test_an_edit_that_keeps_them_passes(self, client, app, admin_headers, tmp_path, writer):
        app.state.policy_store = PolicyStore(_wire(app, tmp_path))
        _create(client, admin_headers, [FIRST])
        _deploy(client, admin_headers, "1.0.0")
        self._lock(client, admin_headers)

        resp = _edit(client, writer, _body(description="x"))

        assert resp.status_code == 200, resp.text

    def test_block_style_alone_changes_no_protected_value(
        self, client, app, admin_headers, tmp_path
    ):
        app.state.policy_store = PolicyStore(_wire(app, tmp_path))
        self._lock(client, admin_headers)
        plain, block = (
            {"fileSets": {"transforms": {"files": {"a": text}}}}
            for text in (".a = 1\n", literal_block(".a = 1\n"))
        )

        assert not app.state.policy_store.enforce_document("helmvars", OVERLAY, plain, block)

    @pytest.mark.parametrize(
        ("write", "override", "status", "stored"),
        [
            pytest.param("source", False, 403, [PLAIN_B], id="source-put-back"),
            pytest.param("source", True, 200, [PLAIN_A], id="source-put-back-override"),
            pytest.param("file", False, 403, [PLAIN_B], id="file-put-back"),
            pytest.param("file", True, 200, [PLAIN_A], id="file-put-back-override"),
            pytest.param("engine", False, 403, [PLAIN_B], id="engine-change"),
            pytest.param("engine", True, 200, None, id="engine-change-override"),
        ],
    )
    def test_a_write_is_compared_with_the_working_version(
        self,
        client,
        app,
        admin_headers,
        tmp_path,
        writer,
        write,
        override,
        status,
        stored,
    ):
        """Deployed holds one program, the working version another an override stored."""
        app.state.policy_store = PolicyStore(_wire(app, tmp_path))
        _create(client, admin_headers, [PLAIN_A])
        _deploy(client, admin_headers, "1.0.0")
        self._lock(client, admin_headers)
        assert _edit(client, admin_headers, _body([PLAIN_B])).status_code == 200
        headers = admin_headers if override else writer

        if write == "file":
            resp = client.put(
                f"{FILES}/{PLAIN_A['name']}",
                json={"content": PLAIN_A["content"]},
                headers=headers,
            )
        elif write == "source":
            resp = _edit(client, headers, _body([PLAIN_A]))
        else:
            resp = _edit(client, headers, _body() | {"transform": {"engine": "vector"}})

        assert resp.status_code == status, resp.text
        assert override or resp.json()["code"] == "protected_var"
        assert _stored() == stored


def _overlays(gc) -> set[str]:
    return {name for name in gc.list("helmvars") if name.startswith("dfe-transform-")}


@pytest.mark.parametrize("through", ["route", "startup"])
@pytest.mark.parametrize(
    ("old", "new"),
    [pytest.param("vrl", "vector", id="to-vector"), pytest.param("vector", "vrl", id="to-vrl")],
)
def test_an_engine_change_lands_whole_or_not_at_all(
    client, app, admin_headers, tmp_path, monkeypatch, audit_events, old, new, through
):
    gc = _wire(app, tmp_path)
    client.post(SOURCES, json=_body() | {"transform": {"engine": old}}, headers=admin_headers)
    _deploy(client, admin_headers, "1.0.0")
    _edit(client, admin_headers, _body() | {"transform": {"engine": new}})
    _registries["source"].set_deployed_version(SOURCE, "2.0.0")
    head = gc.head_revision()
    # The vector overlay is the second one written in either direction.
    broken = f"dfe-transform-vector-{SOURCE}-values"

    def _failing(real):
        def write(cls_name, name, *args, **kwargs):
            if name == broken:
                raise OSError("disk full")
            return real(cls_name, name, *args, **kwargs)

        return write

    def _audited() -> list[tuple[str, str]]:
        return sorted(
            (event["resource_name"], event["change"])
            for event in audit_events
            if event.get("resource_type") == "helmvars"
        )

    audit_events.clear()
    with monkeypatch.context() as fault:
        fault.setattr(gc, "put", _failing(gc.put))
        fault.setattr(gc, "delete", _failing(gc.delete))
        if through == "route":
            failed = client.post(f"{SOURCES}/reconcile-apps", headers=admin_headers)
            assert failed.status_code == 502, failed.text
            assert failed.json()["changes"] == [], failed.text
        else:
            with pytest.raises(OSError, match="disk full"):
                derived.reconcile(
                    gc,
                    _registries["source"],
                    app.state.settings,
                    tenancy=Tenancy.read(app.state.org_registry),
                )

    assert gc.head_revision() == head
    assert _overlays(gc) == {f"dfe-transform-{old}-{SOURCE}-values"}
    assert _audited() == []

    retried = client.post(f"{SOURCES}/reconcile-apps", headers=admin_headers)

    assert retried.status_code == 200, retried.text
    assert _overlays(gc) == {f"dfe-transform-{new}-{SOURCE}-values"}
    assert _audited() == sorted(
        [
            (f"dfe-transform-{old}-{SOURCE}-values", "deleted"),
            (f"dfe-transform-{new}-{SOURCE}-values", "updated"),
        ]
    )


@pytest.mark.parametrize("through", ["route", "startup"])
def test_a_refused_move_leaves_another_sources_change_to_land(
    client, app, admin_headers, tmp_path, monkeypatch, through
):
    gc = _wire(app, tmp_path)
    _create(client, admin_headers)
    _deploy(client, admin_headers, "1.0.0")
    other = _body() | {"source": "other", "match": {"field": "tags.x", "value": "other"}}
    assert client.post(SOURCES, json=other, headers=admin_headers).status_code == 201
    _edit(client, admin_headers, _body() | {"transform": {"engine": "vector"}})
    _registries["source"].set_deployed_version(SOURCE, "2.0.0")
    _registries["source"].set_deployed_version("other", "1.0.0")
    refused = f"dfe-transform-vector-{SOURCE}-values"
    real = gc.put

    def _refusing(cls_name, name, *args, **kwargs):
        if name == refused:
            raise appconfig.SharedInstanceConflictError("source 'edge' cannot share")
        return real(cls_name, name, *args, **kwargs)

    monkeypatch.setattr(gc, "put", _refusing)
    if through == "route":
        resp = client.post(f"{SOURCES}/reconcile-apps", headers=admin_headers)
        assert resp.status_code == 502, resp.text
        assert "source 'edge' cannot share" in resp.json()["detail"]
        done = resp.json()["changes"]
    else:
        done = derived.reconcile(
            gc,
            _registries["source"],
            app.state.settings,
            tenancy=Tenancy.read(app.state.org_registry),
        )

    assert "dfe-transform-vrl/other: deploy instance" in done
    assert not [line for line in done if f"/{SOURCE}:" in line]
    assert _overlays(gc) == {OVERLAY, "dfe-transform-vrl-other-values"}


class TestASourceStoredBeforeItCarriedPrograms:
    """The instance holds programs written on it, and the stored source names none."""

    SITE_A = {"name": "000_parse.vrl", "content": ".a = 1\n"}
    SITE_B = {"name": "010_more.vrl", "content": ".b = 1\n"}

    @pytest.fixture
    def site(self, app, client, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _registries["source"] = SourceRegistry(crud=gc)
        assert _create(client, admin_headers).status_code == 201
        _deploy(client, admin_headers, "1.0.0")
        stored = gc.get("sources", SOURCE)
        for version in stored["versions"].values():
            version["transform"].pop("programs", None)
        gc.put("sources", SOURCE, stored, "seed")
        overlay = gc.get("helmvars", OVERLAY)
        set_path(overlay, "fileSets.transforms.files", [self.SITE_A, self.SITE_B])
        gc.put("helmvars", OVERLAY, overlay, "site")
        return gc

    def test_a_reconcile_keeps_the_programs(self, client, admin_headers, site):
        resp = client.post(f"{SOURCES}/reconcile-apps", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert _rendered(site) == [self.SITE_A, self.SITE_B]

    def test_an_undeploy_and_redeploy_brings_them_back(self, client, admin_headers, site):
        url = f"{SOURCES}/{SOURCE}"
        client.patch(url, json={"state": "dormant"}, headers=admin_headers)
        assert OVERLAY not in site.list("helmvars")

        client.patch(url, json={"state": "active"}, headers=admin_headers)

        assert _rendered(site) == [self.SITE_A, self.SITE_B]

    def test_programs_saved_while_undeployed_win_over_the_parked_copy(
        self, client, admin_headers, site
    ):
        url = f"{SOURCES}/{SOURCE}"
        client.patch(url, json={"state": "dormant"}, headers=admin_headers)
        assert _edit(client, admin_headers, _body([self.SITE_A])).status_code == 200
        _registries["source"].set_deployed_version(
            SOURCE, _registries["source"].get_source(SOURCE).current
        )

        client.patch(url, json={"state": "active"}, headers=admin_headers)

        assert _rendered(site) == [self.SITE_A]

    def test_editing_one_file_keeps_the_other(self, client, admin_headers, site):
        edited = {"name": self.SITE_A["name"], "content": ".a = 2\n"}

        resp = client.put(
            f"{FILES}/{edited['name']}",
            json={"content": edited["content"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert _stored() == [edited, self.SITE_B]
        _deploy(client, admin_headers, resp.json()["source_version"])
        assert _rendered(site) == [edited, self.SITE_B]

    def test_clearing_them_removes_the_block(self, client, admin_headers, site):
        assert _edit(client, admin_headers, _body([])).status_code == 200
        _deploy(client, admin_headers, _registries["source"].get_source(SOURCE).current)

        assert get_path(site.get("helmvars", OVERLAY), "fileSets.transforms.files") is None

    def test_writing_back_what_was_read_keeps_them(self, client, admin_headers, site):
        read = client.get(f"{SOURCES}/{SOURCE}", headers=admin_headers).json()
        transform = read["versions"][read["current"]]["transform"]
        assert transform["programs"] is None

        resp = _edit(client, admin_headers, _body() | {"transform": transform})

        assert resp.status_code == 200, resp.text
        assert _stored() is None
        assert _rendered(site) == [self.SITE_A, self.SITE_B]

    @pytest.mark.parametrize("state", ["active", "dormant"])
    def test_an_export_is_refused_rather_than_leaving_them_behind(
        self, client, admin_headers, site, state
    ):
        client.patch(f"{SOURCES}/{SOURCE}", json={"state": state}, headers=admin_headers)

        resp = client.get(f"{SOURCES}/{SOURCE}/export", headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "programs_not_saved"

    def test_clearing_them_needs_the_app_config_write(self, client, app, api_settings, site):
        feeds = caller_in_group(app, api_settings, "feeds", roles=["ingest_admin"], org_ids=[])

        resp = feeds.request("PUT", f"{SOURCES}/{SOURCE}", json=_body([]))

        assert resp.status_code == 403, resp.text
        assert _rendered(site) == [self.SITE_A, self.SITE_B]


@pytest.mark.parametrize(
    ("role", "codes"),
    [("ingest_admin", ["forbidden"]), ("platform_admin", [])],
    ids=["refused", "allowed"],
)
def test_a_catalogue_entry_with_a_program_passes_the_same_gate(
    client, app, api_settings, admin_headers, tmp_path, monkeypatch, role, codes
):
    _wire(app, tmp_path / "apps")
    entries = tmp_path / "catalogue"
    entries.mkdir()
    block = {"package": "p", "data_stream": "d", "intakes": ["receiver"], "variants": ["any"]}
    entry = _body([FIRST]) | {"catalogue": block}
    (entries / f"{SOURCE}.yaml").write_text(json.dumps(entry), encoding="utf-8")
    loaded = load_source_catalogue(directory=entries)
    monkeypatch.setattr(source_catalogue, "source_catalogue", lambda: loaded)
    headers = admin_headers
    caller = client
    if role == "ingest_admin":
        headers = {}
        caller = caller_in_group(app, api_settings, "feeds", roles=[role], org_ids=[])

    resp = caller.post(
        f"{SOURCES}/from-catalogue", json={"entries": [{"entry": SOURCE}]}, headers=headers
    )

    assert [item["code"] for item in resp.json()["failed"]] == codes, resp.text
    assert _registries["source"].source_exists(SOURCE) is (not codes)
