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

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.gitcrud.engine import get_path
from tests.support.held_callers import caller_in_group
from tests.unit.test_api.test_app_contracts import _wire

SOURCE = "edge"
SOURCES = "/api/v1/sources"
APP = f"/api/v1/apps/dfe-transform-vrl/{SOURCE}"
FILES = f"{APP}/files/transforms"
OVERLAY = f"dfe-transform-vrl-{SOURCE}-values"
FIRST = {"name": "000_parse.vrl", "content": ".a = 1\n"}
SECOND = {"name": "000_parse.vrl", "content": ".a = 2\n"}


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


def _stored(version: str | None = None) -> list[dict]:
    source = _registries["source"].get_source(SOURCE)
    transform = source.version(version or source.current).transform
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
    assert _stored() == []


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
