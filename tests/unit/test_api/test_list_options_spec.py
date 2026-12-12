"""Every list route publishes its sort, search and paging options in the generated spec.

The spec is built the way ``scripts/generate_openapi.py`` builds it. A console reads
``x-scalo.list`` and the ``<OperationId>OrderField`` enums to offer only what the engine accepts.
"""

import pytest
from fastapi import FastAPI
from scalo.api import EXTENSION

from dfe_engine.api.app import create_app
from dfe_engine.hunts.rule_model import SEVERITIES
from dfe_engine.settings import SigmaSettings, load_settings, reset_settings

# operationId -> (path, the fields its search term matches). Every list_query route.
SEARCHABLE_LISTS = {
    "alerts.destinations": ("/api/v1/alerts/destinations", {"name", "description"}),
    "auth.accounts.list": ("/api/v1/auth/accounts", {"username", "name", "email"}),
    "auth.api-keys.list": ("/api/v1/auth/api-keys", {"name", "description"}),
    "auth.groups.list": ("/api/v1/auth/groups", {"name", "description"}),
    "auth.oidc-providers.list": ("/api/v1/auth/oidc-providers", {"name", "display_name"}),
    "field-maps.list": ("/api/v1/field-maps", {"standard", "source"}),
    "hunts.list": (
        "/api/v1/hunts",
        {"name", "display_name", "customers", "rules", "source_table", "target_table"},
    ),
    "orgs.list": ("/api/v1/orgs", {"name", "display_name"}),
    "rules-v2.list": ("/api/v1/rules-v2", {"name", "display_name", "description", "severity"}),
    "rules.list": (
        "/api/v1/rules",
        {"name", "display_name", "source", "hunt_name", "severity"},
    ),
    "schemas.definitions.derived": ("/api/v1/schemas/definitions/derived", {"path", "base"}),
    "schemas.list": ("/api/v1/schemas", {"path"}),
    "services.list": ("/api/v1/services", {"service", "instance"}),
    "sources.list": ("/api/v1/sources", {"source", "display_name", "description"}),
}


@pytest.fixture(autouse=True)
def _clean_settings():
    reset_settings()
    yield
    reset_settings()


@pytest.fixture(scope="module")
def spec() -> dict:
    reset_settings()
    mp = pytest.MonkeyPatch()
    mp.setenv("DFE_ENGINE_ENV", "dev")
    try:
        settings = load_settings().model_copy(
            update={"e2e_server": False, "sigma": SigmaSettings(enabled=True)}
        )
        app: FastAPI = create_app(settings=settings)
        return app.openapi()
    finally:
        mp.undo()
        reset_settings()


def _operations(spec: dict):
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if isinstance(operation, dict) and "operationId" in operation:
                yield method, path, operation


def _query_parameter(operation: dict, name: str) -> dict:
    found = [p for p in operation.get("parameters", []) if p["in"] == "query" and p["name"] == name]
    assert found, f"no query parameter {name!r}"
    return found[0]


@pytest.mark.parametrize("operation_id", sorted(SEARCHABLE_LISTS))
def test_a_list_route_publishes_its_search_and_sort_options(spec, operation_id):
    path, search_fields = SEARCHABLE_LISTS[operation_id]
    operation = spec["paths"][path]["get"]
    options = operation[EXTENSION]["list"]
    schemas = spec["components"]["schemas"]

    assert operation["operationId"] == operation_id
    assert set(options["search"]["fields"]) == search_fields
    assert options["search"]["param"] == "search"
    _query_parameter(operation, "search")
    assert options["page_size"]["over_max"] == "capped"
    assert options["skip"] is True

    order = options["order_by"]
    field_enum = schemas[order["field_schema"].rsplit("/", 1)[1]]["enum"]
    assert sorted(order["fields"]) == sorted(field_enum)
    assert order["default"] in field_enum
    assert order["directions"] == ["asc", "desc"]
    assert schemas[order["schema"].rsplit("/", 1)[1]]["enum"]


def test_every_list_operation_carries_x_scalo_list(spec):
    missing = [
        operation["operationId"]
        for method, _path, operation in _operations(spec)
        if any(
            p["in"] == "query" and p["name"] == "page_size" for p in operation.get("parameters", [])
        )
        and "list" not in operation.get(EXTENSION, {})
    ]

    assert not missing


def test_only_list_routes_carry_x_scalo_list(spec):
    """A route that takes no page_size has none: a create, an item read and a delete."""
    carriers = {
        (method, path): operation["operationId"]
        for method, path, operation in _operations(spec)
        if "list" in operation.get(EXTENSION, {})
    }

    assert {method for method, _path in carriers} == {"get"}
    assert not {"sources.create", "sources.get", "sources.delete"} & set(carriers.values())


@pytest.mark.parametrize(
    ("operation_id", "path"),
    [("auth.accounts.list", "/api/v1/auth/accounts"), ("rules.list", "/api/v1/rules")],
)
def test_the_search_parameter_is_scalos_not_a_route_copy(spec, operation_id, path):
    parameter = _query_parameter(spec["paths"][path]["get"], "search")

    assert parameter is not None
    assert parameter["description"].startswith("Text matched against")


@pytest.mark.parametrize("path", ["/api/v1/rules", "/api/v1/rules-v2"])
def test_the_severity_filter_is_an_enum_of_the_rule_severities(spec, path):
    schema = _query_parameter(spec["paths"][path]["get"], "severity")["schema"]
    values = next(option["enum"] for option in schema["anyOf"] if "enum" in option)

    assert set(values) == SEVERITIES


@pytest.mark.parametrize(
    ("path", "name", "values"),
    [
        ("/api/v1/gitops/log", "group_by", {"scope", "actor", "type", "day"}),
        ("/api/v1/library", "state", {"enabled", "disabled", "deprecated"}),
    ],
)
def test_a_fixed_set_filter_publishes_its_values(spec, path, name, values):
    schema = _query_parameter(spec["paths"][path]["get"], name)["schema"]
    options = schema["anyOf"]
    found = next(option for option in options if option.get("type") != "null")
    if "$ref" in found:
        found = spec["components"]["schemas"][found["$ref"].rsplit("/", 1)[1]]

    assert set(found["enum"]) == values
