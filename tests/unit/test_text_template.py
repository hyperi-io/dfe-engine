"""render_template fills bare placeholders and nothing else."""

import pytest

from dfe_engine.text_template import render_template

_CONTEXT = {"hunt_name": "h1", "result_count": 3, "customer": "acme"}


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("Alert: {hunt_name}", "Alert: h1"),
        ("{result_count} hits for {customer}", "3 hits for acme"),
        ("{match_count} grouped", "{match_count} grouped"),  # absent key stays
        ("{{literal}} {hunt_name}", "{literal} h1"),
        ("{hunt_name:>9999999999}", "{hunt_name:>9999999999}"),  # no format spec
        ("{hunt_name.__class__}", "{hunt_name.__class__}"),  # no attribute access
        ("{hunt_name[0]}", "{hunt_name[0]}"),  # no indexing
        ("{hunt_name!r}", "{hunt_name!r}"),  # no conversion
        ("{", "{"),
        ("", ""),
    ],
)
def test_render_template(template: str, expected: str):
    assert render_template(template, _CONTEXT) == expected


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{hunt_name} {customer}", "h1 acme"),
        ("{hunt_name:>9999999999}", "{hunt_name:>9999999999}"),  # literal, not a lookup
    ],
)
def test_render_template_strict_fills_known_names(template: str, expected: str):
    assert render_template(template, _CONTEXT, strict=True) == expected


def test_render_template_strict_raises_on_unknown_name():
    with pytest.raises(KeyError, match="match_count"):
        render_template("{hunt_name} {match_count}", _CONTEXT, strict=True)
