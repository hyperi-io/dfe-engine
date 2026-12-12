#  Project:      dfe-engine
#  File:         tests/unit/test_parse_properties.py
#  Purpose:      Property tests over the parsers that read operator-written text
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Hostile operator text reaches each parser and fails only the way it documents."""

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from ruamel.yaml import YAMLError

from dfe_engine.hunts.schedule import MAX_INTERVAL_SECONDS, parse_interval
from dfe_engine.text_template import render_template
from dfe_engine.yaml_utils import yaml_load_string

FUZZ = settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])

# Text biased towards each parser's own syntax, so examples reach past the first refusal.
CRON_TEXT = st.text(alphabet="0123456789*/,- ?LW#smhdw\t", max_size=60)
TEMPLATE_TEXT = st.text(alphabet=st.sampled_from("{}:>.[]_ab0!\n"), max_size=200)
YAML_TEXT = st.text(alphabet=st.sampled_from("{}[]:-&*!|>'\"#\n\t abc0"), max_size=400)


@FUZZ
@given(st.one_of(CRON_TEXT, st.text(max_size=60)))
def test_a_schedule_is_an_interval_under_the_ceiling_or_a_value_error(value):
    try:
        interval = parse_interval(value)
    except ValueError:
        return
    assert interval <= MAX_INTERVAL_SECONDS


@FUZZ
@given(
    TEMPLATE_TEXT,
    st.dictionaries(st.sampled_from(["a", "b", "_", "ab"]), st.text(max_size=20), max_size=4),
)
def test_a_template_renders_without_raising_and_grows_only_by_its_values(template, context):
    longest = max((len(value) for value in context.values()), default=1)

    rendered = render_template(template, context)

    assert len(rendered) <= len(template) * max(1, longest)


@FUZZ
@given(st.one_of(YAML_TEXT, st.text(max_size=200)))
def test_yaml_text_loads_or_raises_a_yaml_error(text):
    try:
        yaml_load_string(text)
    except YAMLError:
        pass
