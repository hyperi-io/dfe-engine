"""The route map generator refuses a plan that disagrees with the app or the hierarchy.

``test_openapi_spec_committed.py`` holds the committed page to the app. These tests
break one input at a time and check that the generator names it, and that a
consumer's path resolves to the route it calls.
"""

import json
import re
from pathlib import Path
from types import ModuleType

import pytest
from common.openapi_tools import load_route_map

from dfe_engine.api.app import create_app
from dfe_engine.api.conventions import protocol_paths
from dfe_engine.settings import SigmaSettings, load_settings, reset_settings

TEMPLATES = (
    "/api/v1/sources",
    "/api/v1/sources/catalogue",
    "/api/v1/sources/{name}",
    "/api/v1/sources/{name}/deploy",
)


@pytest.fixture(autouse=True)
def _clean_settings():
    reset_settings()
    yield
    reset_settings()


@pytest.fixture
def route_map() -> ModuleType:
    return load_route_map()


def _row(route_map, old: str, status: str, new: str | None = None, note: str | None = None):
    method, path = old.split(" ", 1)
    new_method, new_path = new.split(" ", 1) if new else (method, path)
    return route_map.Row(method, path, status, new_method, new_path, None, note)


def test_a_served_operation_with_no_row_is_refused(route_map):
    with pytest.raises(route_map.RouteMapError, match="the plan has no row for it"):
        route_map.check_plan([], {"GET /api/v1/sources"})


def test_a_row_for_an_operation_nobody_serves_is_refused(route_map):
    rows = [_row(route_map, "GET /api/v1/gone", "decide", note="q")]

    with pytest.raises(route_map.RouteMapError, match="neither it nor its new path is served"):
        route_map.check_plan(rows, set())


@pytest.mark.parametrize(
    ("new", "refusal"),
    [
        ("GET /api/v1/source", "not plural"),
        ("GET /api/v1/widgets", "not a declared root"),
        ("GET /api/v1/sources/{source}/rules/{rule}/parts/{part}/bits/{bit}", "over 3"),
    ],
)
def test_a_new_path_the_hierarchy_refuses_is_refused(route_map, new, refusal):
    rows = [_row(route_map, "GET /api/v1/sources", "moved", new)]

    with pytest.raises(route_map.RouteMapError, match=refusal):
        route_map.check_plan(rows, {"GET /api/v1/sources"})


def test_two_rows_moving_to_one_operation_are_refused(route_map):
    rows = [
        _row(route_map, "GET /api/v1/a", "moved", "GET /api/v1/sources"),
        _row(route_map, "GET /api/v1/b", "moved", "GET /api/v1/sources"),
    ]

    with pytest.raises(route_map.RouteMapError, match=r"sources\.list: the target of"):
        route_map.check_plan(rows, {"GET /api/v1/a", "GET /api/v1/b"})


def test_a_merge_into_an_operation_no_row_produces_is_refused(route_map):
    rows = [_row(route_map, "POST /api/v1/sources", "merged", "PUT /api/v1/sources/{source}")]

    with pytest.raises(route_map.RouteMapError, match="no moved or unchanged row produces"):
        route_map.check_plan(rows, {"POST /api/v1/sources"})


def test_a_row_whose_route_has_already_moved_passes(route_map):
    rows = [_row(route_map, "GET /api/v1/kafka/topics", "moved", "GET /api/v1/deployment/topics")]

    route_map.check_plan(rows, {"GET /api/v1/deployment/topics"})


def test_the_committed_plan_freezes_exactly_the_protocol_routers(route_map, monkeypatch):
    """The plan's protocol rows and the conformance exemptions are one list, read twice."""
    monkeypatch.setenv("DFE_ENGINE_ENV", "dev")
    settings = load_settings().model_copy(
        update={"e2e_server": False, "sigma": SigmaSettings(enabled=True)}
    )
    app = create_app(settings=settings)
    rows, _ = route_map.load_plan()

    frozen = {row.path for row in rows if row.note == "protocol"}

    assert frozen == set(protocol_paths(app.routes))


@pytest.mark.parametrize(
    ("text", "named"),
    [
        (
            "fetch(`/api/v1/sources/${encodeURIComponent(name)}/deploy`)",
            "/api/v1/sources/{name}/deploy",
        ),
        ("client.get('/api/v1/sources/catalogue')", "/api/v1/sources/catalogue"),
        ('client.get("/api/v1/sources/{name}", pathParams)', "/api/v1/sources/{name}"),
        ('f"/api/v1/sources/{source}"', "/api/v1/sources/{name}"),
        ("'/api/v1/sources/' + name", "/api/v1/sources/{name}"),
        ("curl $ENGINE/api/v1/sources?page_size=5", "/api/v1/sources"),
    ],
)
def test_a_consumer_path_resolves_to_the_route_it_calls(route_map, text, named):
    templates = [(path, route_map.template_parts(path)) for path in TEMPLATES]

    found, unmatched = route_map.paths_named(text, templates)

    assert (found, unmatched) == ({named}, set())


def test_another_services_path_matches_no_route(route_map):
    templates = [(path, route_map.template_parts(path)) for path in TEMPLATES]

    found, unmatched = route_map.paths_named('"/api/v1/namespaces/dfe/pods"', templates)

    assert (found, unmatched) == (set(), {"/api/v1/namespaces/dfe/pods"})


_SPEC_FILE = Path(__file__).resolve().parents[2] / "openapi" / "openapi.json"
_NOTE_REF = re.compile(r"\[(\d+)\]$")


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split(" | ")]


def _read_page(page: str) -> dict[str, list]:
    """The page's table rows by kind, and the note numbers each routing table cites and lists."""
    found: dict[str, list] = {"routing": [], "names": [], "frozen": [], "open": [], "unlisted": []}
    cited: list[set[str]] = []
    listed: list[set[str]] = []
    heading = ""
    header: list[str] = []
    lines = page.split("\n")
    for index, line in enumerate(lines):
        if line.startswith("#"):
            heading = line.lstrip("# ")
        if line.startswith("| ") and lines[index + 1].startswith("| ---"):
            header = _cells(line)
            if header[:2] == ["Old", "New"]:
                cited.append(set())
            continue
        if line.startswith("| ---") or not line.startswith("| `"):
            continue
        row = _cells(line)
        if header[:2] == ["Old", "New"]:
            found["routing"].append(row)
            if ref := _NOTE_REF.search(row[2]):
                cited[-1].add(ref.group(1))
        elif header[:2] == ["New", "Operation id"]:
            found["names"].append(row)
        elif header[:3] == ["Operation", "Operation id", "CLI"]:
            found["frozen"].append(row)
        elif heading == "Not in the schema":
            found["unlisted"].append(row)
        else:
            found["open"].append(row)
    for index, line in enumerate(lines):
        if line == "Notes:":
            numbers = set()
            for item in lines[index + 2 :]:
                if not item or not item[0].isdigit():
                    break
                numbers.add(item.split(".", 1)[0])
            listed.append(numbers)
    found["cited"] = cited
    found["listed"] = listed
    return found


def test_the_rendered_page_holds_every_planned_operation_once(route_map):
    """A render that drops or doubles a row changes a count the plan fixes."""
    spec = json.loads(_SPEC_FILE.read_text(encoding="utf-8"))
    rows, notes = route_map.load_plan()

    page = route_map.build(spec)
    shown = _read_page(page)

    placed = [row for row in rows if row.status in route_map.PLACED]
    frozen = [row for row in rows if row.status == "frozen"]
    open_rows = [row for row in rows if row.status in {"decide", "removed"}]

    def key(row):
        return f"`{row.method} {row.path.removeprefix(route_map.API_PREFIX)}`"

    assert sorted(row[0] for row in shown["routing"]) == sorted(key(row) for row in placed)
    assert sorted(row[0] for row in shown["frozen"]) == sorted(key(row) for row in frozen)
    assert sorted(row[0] for row in shown["open"]) == sorted(key(row) for row in open_rows)
    assert len(shown["names"]) == len({(row.new_method, row.new_path) for row in placed})
    assert [numbers for numbers in shown["cited"] if numbers] == shown["listed"]
    assert [note for note in notes.values() if note not in page] == []


def test_a_route_the_spec_leaves_out_is_listed_on_its_own(route_map):
    spec = json.loads(_SPEC_FILE.read_text(encoding="utf-8"))

    page = route_map.build(spec, ["GET /api/v1/operations/{operation}/stream"])

    unlisted = _read_page(page)["unlisted"]
    assert [row[0] for row in unlisted] == ["`GET /operations/{operation}/stream`"]
    assert "## Not in the schema" in page
    assert "## Not in the schema" not in route_map.build(spec)


def test_the_operation_stream_is_served_but_not_in_the_schema(route_map, monkeypatch):
    monkeypatch.setenv("DFE_ENGINE_ENV", "dev")
    settings = load_settings().model_copy(
        update={"e2e_server": False, "sigma": SigmaSettings(enabled=True)}
    )
    app = create_app(settings=settings)

    unlisted = route_map.unlisted_operations(app, app.openapi())

    assert "GET /api/v1/operations/{operation}/stream" in unlisted
    assert all(key.split(" ", 1)[1].startswith("/api/v1/") for key in unlisted)


def test_a_question_named_for_a_root_is_refused(route_map):
    rows = [
        _row(route_map, "GET /api/v1/kafka/topics", "moved", "GET /api/v1/deployment/topics"),
        _row(route_map, "GET /api/v1/gone", "decide", note="deployment"),
    ]

    with pytest.raises(route_map.RouteMapError, match="takes the root's heading anchor"):
        route_map.check_plan(rows, {"GET /api/v1/deployment/topics", "GET /api/v1/gone"})
