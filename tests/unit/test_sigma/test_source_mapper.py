#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_source_mapper.py
#  Purpose:      Which sources take a log source's rules, and what a view maps
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A source's sigma view: the log sources it serves and the fields it maps."""

import pytest

from dfe_engine.api import deps
from dfe_engine.api.app import _feed_sources
from dfe_engine.feeds.types import Bound, Waiting
from dfe_engine.feeds.types import SourceView as BindingView
from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import FieldMapError, FieldMapRegistry
from dfe_engine.fieldmap.resolver import view_mappings
from dfe_engine.settings import DFESettings
from dfe_engine.sigma.feed_type import SigmaFeedType
from dfe_engine.sigma.source_mapper import rule_fields, serves
from dfe_engine.source.models import Source, SourceView, SourceWriteRequest, source_from_write
from dfe_engine.source.registry import SourceRegistry

_OWN = {"EventID": "event_id", "Image": "process_name"}


def _view(taxonomy: str | None = "windows", **kwargs) -> SourceView:
    return SourceView(standard="sigma", taxonomy=taxonomy, **kwargs)


@pytest.mark.parametrize(
    ("view", "wanted", "taken"),
    [
        pytest.param(_view(), {"product": "windows"}, True, id="product"),
        pytest.param(_view(), {"product": "Windows"}, True, id="product_any_case"),
        pytest.param(_view(), {"product": "macos"}, False, id="other_product"),
        pytest.param(_view(), {}, False, id="rule_naming_nothing"),
        pytest.param(_view(None), {"product": "windows"}, False, id="view_naming_no_product"),
        pytest.param(
            _view(service="audit"),
            {"product": "windows", "service": "sysmon"},
            False,
            id="other_service",
        ),
        pytest.param(
            _view(service="sysmon"),
            {"product": "windows", "service": "Sysmon"},
            True,
            id="its_service",
        ),
        pytest.param(
            _view(), {"product": "windows", "service": "sysmon"}, True, id="view_naming_no_service"
        ),
        pytest.param(
            _view(category="process_creation"),
            {"category": "process_creation"},
            True,
            id="declared_category_with_no_product",
        ),
        pytest.param(
            _view(log_sources=[{"category": "process_creation", "service": "", "where": []}]),
            {"category": "process_creation"},
            True,
            id="an_empty_facet_is_an_unset_one",
        ),
    ],
)
def test_a_source_takes_the_rules_of_its_log_sources(view, wanted, taken):
    log_source = {"product": None, "category": None, "service": None} | wanted

    assert serves(view, **log_source) is taken


@pytest.fixture
def fm_registry(tmp_path):
    (tmp_path / "field-maps").mkdir()
    reg = FieldMapRegistry(
        field_maps_directory=tmp_path / "field-maps",
        writable=True,
        refresh_interval=0,
        shipped_directory=tmp_path / "no-shipped-maps",
    )
    yield reg
    reg.close()


def _map(source: str | None, **mappings: str) -> FieldMap:
    return FieldMap(standard="sigma", source=source, mappings=mappings)


@pytest.mark.parametrize(
    ("maps", "view", "expected"),
    [
        pytest.param([], _view(custom_mappings=_OWN), _OWN, id="own_alone"),
        pytest.param(
            [_map(None, EventID="registry_id", Extra="extra")],
            _view(custom_mappings=_OWN),
            _OWN | {"Extra": "extra"},
            id="own_wins_over_the_registry",
        ),
        pytest.param(
            [_map(None, User="default_user"), _map("windows-audit", User="win_user")],
            _view(),
            {"User": "win_user"},
            id="source_map_over_the_default",
        ),
        pytest.param(
            [_map("windows-audit", User="by_name"), _map("corp-pin", User="pinned")],
            _view(field_map="corp-pin"),
            {"User": "pinned"},
            id="pinned_map",
        ),
        pytest.param(
            [_map("corp-pin", User="pinned")],
            _view(field_map="sigma/corp-pin"),
            {"User": "pinned"},
            id="pinned_with_its_standard",
        ),
    ],
)
def test_what_a_view_maps(fm_registry, maps, view, expected):
    for field_map in maps:
        fm_registry.save_map(field_map)

    assert view_mappings(view, "sigma", "windows-audit", fm_registry) == expected


def test_a_pin_on_another_standard_s_map_is_refused(fm_registry):
    fm_registry.save_map(_map("corp-pin", User="pinned"))

    with pytest.raises(FieldMapError, match="ecs"):
        view_mappings(_view(field_map="ecs/corp-pin"), "sigma", "windows-audit", fm_registry)


def test_a_source_that_lands_in_the_shared_table_has_no_fields_for_a_rule(fm_registry):
    source = Source.model_validate(
        {
            "source": "cloud-feed",
            "fetcher": {"source_type": "aws", "topic": "main", "config": {}},
            "views": [{"standard": "sigma", "taxonomy": "aws"}],
        }
    )

    with pytest.raises(ValueError, match="shared main table"):
        rule_fields(
            source,
            column_types={"_json": "JSON"},
            field_maps=fm_registry,
            default_standard="ecs",
        )


def _write(name: str, **changes) -> SourceWriteRequest:
    return SourceWriteRequest.model_validate(
        {
            "source": name,
            "display_name": name,
            "match": {"field": "tags.collector.type", "value": name},
            "header": {"type": "timeseries", "version": "1.0.0"},
            **changes,
        }
    )


def test_a_disabled_source_and_one_with_no_table_of_its_own_get_no_rules(tmp_path, monkeypatch):
    registry = SourceRegistry(sources_directory=tmp_path / "sources", writable=True)
    registry.create_source_from_write(_write("on-source"))
    registry.create_source_from_write(_write("off-source", enabled=False))
    fetcher = {"source_type": "okta", "topic": "main", "config": {}}
    registry.create_source_from_write(_write("shared-source", fetcher=fetcher, match=None))
    monkeypatch.setitem(deps._registries, "source", registry)

    found = _feed_sources(DFESettings(env="dev", config_dir=str(tmp_path / "engine")))

    assert {*found.views, *found.blocked} == {"on-source"}
    assert sorted(found.left_out) == ["off-source", "shared-source"]
    assert found.left_out["off-source"] == "it is disabled"
    assert "no table of its own" in found.left_out["shared-source"]


@pytest.mark.parametrize(("standard", "outcome"), [("sigma", Bound), ("ecs", Waiting)])
def test_a_view_naming_no_standard_follows_the_deployment_s(standard: str, outcome: type):
    shipped = FieldMapRegistry(field_maps_directory="")
    write = _write("events", views=[{"taxonomy": "windows"}])
    definition = source_from_write(write, source_name="events").to_yaml_dict()
    types = {"_json": "JSON"}
    view = BindingView("events", "db", "events", frozenset(types), definition, types)
    sigma = SigmaFeedType(field_maps=lambda: shipped, default_standard=lambda: standard)
    rule = (
        "title: a\nlogsource:\n    product: windows\n"
        "detection:\n    s:\n        EventKind: hit\n    condition: s\n"
    )

    binding = sigma.bind(rule, (), view)

    assert isinstance(binding, outcome), binding
