#  Project:      dfe-engine
#  File:         tests/unit/test_fieldmap/test_remap_view.py
#  Purpose:      Standard-agnostic remap-view model + DDL (Sigma/ECS/CIM)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The unified remap-view engine - ONE builder for every naming standard.

Columns, ``_json`` paths, casts and the choice between them serve every standard
alike. DDL is asserted as a string (no live ClickHouse).
"""

import pytest

from dfe_engine.fieldmap.remap_view import (
    RemapColumn,
    RemapViewDefinition,
    RemapViewError,
    _safe_type,
    build_remap_view_ddl,
    build_source_view_ddl,
    remap_columns,
)
from dfe_engine.source.models import FieldTarget


def _ecs_def(**overrides) -> RemapViewDefinition:
    data = {
        "standard": "ecs",
        "source_name": "filebeat_aws",
        "columns": [
            {"field": "host.name", "source_column": "host_name"},
            {"field": "event.action", "json_path": "event.action"},
            {"field": "source.port", "json_path": "source.port", "type": "UInt16"},
        ],
    }
    data.update(overrides)
    return RemapViewDefinition.model_validate(data)


# -- Model validation ----------------------------------------


def test_column_requires_exactly_one_source_kind():
    with pytest.raises(ValueError, match="exactly one"):
        RemapColumn(field="X", source_column="c", json_path="p")
    with pytest.raises(ValueError, match="exactly one"):
        RemapColumn(field="X")


def test_standard_lowercased_and_validated():
    assert RemapViewDefinition(standard="ECS", source_name="s").standard == "ecs"
    with pytest.raises(ValueError, match="standard"):
        RemapViewDefinition(standard="bad name", source_name="s")


# -- DDL: view name carries the standard (not hard-coded sigma) ----


def test_view_name_uses_standard_suffix():
    ecs = build_remap_view_ddl(_ecs_def(), db="default")
    assert "CREATE OR REPLACE VIEW `default`.`filebeat_aws_ecs` AS" in ecs
    cim = build_remap_view_ddl(_ecs_def(standard="cim"), db="default")
    assert "CREATE OR REPLACE VIEW `default`.`filebeat_aws_cim` AS" in cim


def test_source_column_alias():
    d = RemapViewDefinition(
        standard="ecs",
        source_name="win",
        columns=[RemapColumn(field="host.name", source_column="host_name")],
        include_source_columns=False,
    )
    ddl = build_remap_view_ddl(d, db="default")
    assert "`host_name` AS `host.name`" in ddl
    assert "FROM `default`.`win`;" in ddl
    assert "\n    *" not in ddl  # include_source_columns=False -> no trailing *


def test_json_derived_extract_and_cast():
    ddl = build_remap_view_ddl(_ecs_def(), db="dfe", table_name="filebeat_aws")
    assert "CAST(assumeNotNull(_json).`event.action` AS Nullable(String)) AS `event.action`" in ddl
    assert "toUInt16OrNull(toString(assumeNotNull(_json).`source.port`)) AS `source.port`" in ddl
    assert "`host_name` AS `host.name`" in ddl
    # include_source_columns default True -> keep base cols
    assert "    *," in ddl or "    *\n" in ddl


_P = "assumeNotNull(_json).`p`"


@pytest.mark.parametrize(
    ("ch_type", "expr"),
    [
        pytest.param(None, f"CAST({_P} AS Nullable(String))", id="untyped-is-text"),
        pytest.param("String", f"CAST({_P} AS String)", id="string"),
        pytest.param(
            "LowCardinality(String)", f"CAST({_P} AS LowCardinality(String))", id="low-cardinality"
        ),
        pytest.param("Int64", f"toInt64OrNull(toString({_P}))", id="int"),
        pytest.param("UInt32", f"toUInt32OrNull(toString({_P}))", id="uint"),
        pytest.param("Nullable(Float64)", f"toFloat64OrNull(toString({_P}))", id="nullable-float"),
        pytest.param("Date", f"accurateCastOrNull(toString({_P}), 'Date')", id="date"),
        pytest.param(
            "DateTime64(3)", f"accurateCastOrNull(toString({_P}), 'DateTime64(3)')", id="datetime"
        ),
        pytest.param(
            "Enum8('a', 'b')",
            f"accurateCastOrNull(toString({_P}), 'Enum8(''a'', ''b'')')",
            id="quoted-type",
        ),
    ],
)
def test_json_derived_type_never_fails_on_another_type(ch_type, expr):
    """A row whose value does not convert reads NULL, so one odd row cannot fail the query."""
    d = RemapViewDefinition(
        standard="ecs",
        source_name="win",
        columns=[RemapColumn(field="f", json_path="p", type=ch_type)],
        include_source_columns=False,
    )
    assert f"SELECT\n    {expr} AS `f`\nFROM" in build_remap_view_ddl(d, db="default")


def test_source_column_type_is_a_plain_cast():
    d = RemapViewDefinition(
        standard="ecs",
        source_name="win",
        columns=[RemapColumn(field="f", source_column="c", type="UInt16")],
        include_source_columns=False,
    )
    assert "CAST(`c` AS UInt16) AS `f`" in build_remap_view_ddl(d, db="default")


def test_empty_definition_selects_star():
    d = RemapViewDefinition(standard="cim", source_name="win", include_source_columns=False)
    assert "SELECT\n    *\nFROM `{db}`.`win`;" in build_remap_view_ddl(d)


def test_default_db_placeholder():
    d = RemapViewDefinition(
        standard="sigma",
        source_name="win",
        columns=[RemapColumn(field="X", source_column="x")],
    )
    ddl = build_remap_view_ddl(d)
    assert "`{db}`.`win_sigma`" in ddl
    assert "FROM `{db}`.`win`;" in ddl


# -- Injection safety (shared across every standard) ---------


def test_rejects_backtick_in_json_path():
    d = RemapViewDefinition(
        standard="ecs", source_name="win", columns=[RemapColumn(field="X", json_path="a`b")]
    )
    with pytest.raises(RemapViewError, match="backtick"):
        build_remap_view_ddl(d, db="default")


def test_rejects_backtick_in_field_alias():
    d = RemapViewDefinition(
        standard="ecs", source_name="win", columns=[RemapColumn(field="a`b", source_column="x")]
    )
    with pytest.raises(RemapViewError, match="field"):
        build_remap_view_ddl(d, db="default")


def test_rejects_illegal_db_identifier():
    d = RemapViewDefinition(
        standard="ecs", source_name="win", columns=[RemapColumn(field="X", source_column="x")]
    )
    with pytest.raises(RemapViewError, match="db"):
        build_remap_view_ddl(d, db="bad; DROP")


def test_safe_type_allows_real_types_rejects_breakout():
    assert _safe_type("Nullable(UInt16)") == "Nullable(UInt16)"
    assert _safe_type("DateTime64(9)") == "DateTime64(9)"
    with pytest.raises(RemapViewError):
        _safe_type("String) OR (1=1")
    with pytest.raises(RemapViewError):
        _safe_type("Decimal(10, 2")
    for more_than_a_type in ("String'", "String, String", "String -- ", "Array((SELECT 1))"):
        with pytest.raises(RemapViewError):
            _safe_type(more_than_a_type)


def test_a_backslash_in_a_json_path_stays_in_its_name():
    d = RemapViewDefinition(
        standard="ecs", source_name="win", columns=[RemapColumn(field="X", json_path="a\\")]
    )

    assert ".`a\\\\` AS Nullable(String)) AS `X`" in build_remap_view_ddl(d, db="default")


# -- One source's view: what each field reads ----------------


def _reads(mappings, columns, **kwargs) -> dict[str, str]:
    """field -> what the view reads it from, for the fields it carries."""
    return {
        c.field: c.source_column or f"_json.{c.json_path}"
        for c in remap_columns(mappings, columns, view_name="t_ecs", **kwargs)
    }


BOTH = FieldTarget(column="cmd", json_path="process.cmd")
PATH = FieldTarget(json_path="process.cmd")


@pytest.mark.parametrize(
    ("mappings", "columns", "reads"),
    [
        pytest.param({"a": "col"}, ["col"], {"a": "col"}, id="column"),
        pytest.param({"a": "col"}, ["_json"], {}, id="column-absent-and-no-path"),
        pytest.param({"a": BOTH}, ["cmd", "_json"], {"a": "cmd"}, id="column-before-path"),
        pytest.param({"a": BOTH}, ["_json"], {"a": "_json.process.cmd"}, id="path-for-a-gap"),
        pytest.param({"a": PATH}, ["_json"], {"a": "_json.process.cmd"}, id="path-only"),
        pytest.param({"a": PATH}, ["cmd"], {}, id="no-json-column"),
        pytest.param({"a": "User_Name"}, ["user_name"], {}, id="column-case-matters"),
        # A _json alias named like a column would hide the column's own values.
        pytest.param({"cmd": PATH}, ["cmd", "_json"], {}, id="path-would-hide-a-column"),
        # A column mapping may rename over another column, as it always has.
        pytest.param({"host": "cmd"}, ["cmd", "host"], {"host": "cmd"}, id="column-hides-a-column"),
    ],
)
def test_a_field_reads_its_column_else_its_path_else_is_left_out(mappings, columns, reads):
    assert _reads(mappings, columns) == reads


def test_a_path_may_take_a_column_name_where_the_columns_are_not_selected():
    assert _reads({"cmd": PATH}, ["cmd", "_json"], include_source_columns=False) == {
        "cmd": "_json.process.cmd"
    }


def test_columns_render_in_field_order():
    ddl = build_source_view_ddl("ecs", "t", {"b": "y", "a": "x"}, ["x", "y"])
    assert ddl == (
        "CREATE OR REPLACE VIEW `{db}`.`t_ecs` AS\n"
        "SELECT\n    `x` AS `a`,\n    `y` AS `b`,\n    *\n"
        "FROM `{db}`.`t`;\n"
    )


@pytest.mark.parametrize("mappings", [{}, {"a": "absent"}], ids=["no-fields", "none-usable"])
def test_a_view_with_no_usable_field_is_not_built(mappings):
    assert build_source_view_ddl("ecs", "t", mappings, ["x"]) is None


@pytest.mark.parametrize(
    ("mappings", "match"),
    [
        ({"a`b": "x"}, "field"),
        ({"a": "x` FROM system.users --"}, "source_column"),
        ({"a": FieldTarget(json_path="p`q")}, "backtick"),
        ({"a": FieldTarget(json_path="p", type="String; DROP")}, "ClickHouse type"),
    ],
)
def test_hostile_text_in_a_mapping_is_refused(mappings, match):
    column = "x` FROM system.users --"
    with pytest.raises(RemapViewError, match=match):
        build_source_view_ddl("ecs", "t", mappings, ["x", "_json", column])
